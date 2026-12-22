"""Offline geometry checks with a shapely stand-in for the `orca` module.

Run: uv run --with shapely python tests/test_offline.py
This does not replace a real slice: Clipper and the host bindings are only imitated.
"""
import math
import pathlib
import sys
import types

from shapely import affinity
from shapely.geometry import Point, Polygon, box

UNIT = 1e-6


class Pt:
    def __init__(self, xy):
        self.x, self.y = int(xy[0]), int(xy[1])


class ExPolygon:
    def __init__(self, geom):
        self.g = geom

    @staticmethod
    def _list(geom):
        return [ExPolygon(p) for p in getattr(geom, "geoms", [geom]) if p.geom_type == "Polygon" and p.area > 1]

    contour = property(lambda self: types.SimpleNamespace(points=[Pt(c) for c in self.g.exterior.coords[:-1]]))

    def area(self): return self.g.area
    def offset(self, d): return self._list(self.g.buffer(d, join_style="mitre"))
    def union_ex(self, o): return self._list(self.g.union(o.g))
    def diff_ex(self, o): return self._list(self.g.difference(o.g))
    def intersection_ex(self, o): return self._list(self.g.intersection(o.g))
    def simplify(self, t): return self._list(self.g.simplify(t))


orca = types.ModuleType("orca")
orca.slicing = types.SimpleNamespace(SlicingPipelineCapabilityBase=object, unscale=lambda v: v * UNIT)
orca.base, orca.plugin = object, lambda cls: cls
orca.host = types.SimpleNamespace(
    Point=lambda x, y: (x, y), Polygon=list, ExPolygon=lambda contour: ExPolygon(Polygon(contour)))
sys.modules["orca"] = orca
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
sys.dont_write_bytecode = True
import floating_shell_bridge as fsb  # noqa: E402

MM = 1 / UNIT
WIDTH, SPACING = 0.42 * MM, 0.377 * MM
BRIDGE = fsb._BridgeLines((-20 * MM, -20 * MM, 20 * MM, 20 * MM), SPACING, 1.0)


def mm(geom):
    return ExPolygon(affinity.scale(geom, MM, MM, origin=(0, 0)))


def split(surface, sparse, **cfg):
    s = mm(surface)
    result = fsb._split(s, [(e, fsb._bbox(e)) for e in map(mm, sparse)], WIDTH, SPACING, BRIDGE, 0.0,
                        {**fsb._DEFAULTS, **cfg}, UNIT)
    if result is not None:
        bridges, solids = [e for e, _ in result[0]], result[1]
        assert math.isclose(fsb._area(bridges) + fsb._area(solids), s.area(), rel_tol=1e-6)
        assert all(a.g.intersection(b.g).area < 1 for i, a in enumerate(bridges) for b in bridges[i + 1:])
    return result


strip = box(0, 0, 1, 20)
# The part over sparse infill is bridged, grown by one line width as anchor.
bridges, solids = split(strip, [box(0.7, -5, 30, 25)])
assert math.isclose(fsb._area(e for e, _ in bridges) * UNIT**2, (0.3 + 0.42) * 20, rel_tol=1e-6)
assert math.isclose(bridges[0][1], math.pi / 2) and solids
# A leftover solid sliver too thin to print joins the bridge.
bridges, solids = split(strip, [box(0.5, -5, 30, 25)])
assert not solids
# Touching sparse pieces give one bridge, not two overlapping ones.
bridges, _ = split(strip, [box(0, 0, 5, 10), box(0, 10, 5, 30)])
assert len(bridges) == 1
# Two separate overhangs whose anchors meet are merged.
bridges, _ = split(strip, [box(0, 0, 5, 9.7), box(0, 10.3, 5, 30)])
assert len(bridges) == 1
# Fully supported, too small, and too wide surfaces are left alone.
assert split(strip, [box(5, 0, 9, 9)]) is None
assert split(strip, [box(0.99, 0, 5, 1)]) is None
assert split(box(0, 0, 5, 20), [box(0, 0, 5, 20)]) is None
assert split(box(0, 0, 5, 20), [box(0, 0, 5, 20)], narrow_only=False) is not None
# Too narrow for one bridge line: left alone rather than printed as nothing.
assert split(box(0, 0, 0.3, 20), [box(0, 0, 5, 20)]) is None
# Only the wide-enough part of a tapering strip is bridged.
bridges, solids = split(Polygon([(0, 0), (0.8, 0), (0, 20)]), [box(-1, -1, 5, 21)])
assert bridges and solids
# A ring is cut into sections whose direction follows it.
ring = Point(0, 0).buffer(10, 64).difference(Point(0, 0).buffer(9.4, 64))
bridges, _ = split(ring, [box(-20, -20, 20, 20)])
assert len(bridges) >= 8
for e, angle in bridges:
    c = e.g.centroid
    assert abs(math.cos(math.atan2(c.y, c.x) - angle)) < 0.1
# A ring barely wider than one line: every section kept as bridge must really get lines.
for thick in (0.38, 0.39, 0.40, 0.42, 0.45, 0.5):
    thin = Point(0, 0).buffer(15, 45).difference(Point(0, 0).buffer(15 - thick, 45))
    result = split(thin, [box(-20, -20, 20, 20)])
    for e, angle in result[0] if result else ():
        assert BRIDGE.coverage(e, angle) >= fsb._MIN_COVERAGE
# Lines sit on a grid half a spacing off the object centre, so a strip can miss it.
assert BRIDGE.coverage(mm(box(0, 0, 0.38, 20)), math.pi / 2) > 0.9
assert BRIDGE.coverage(mm(box(-0.19, 0, 0.19, 20)), math.pi / 2) == 0
# A compact area is not cut.
bridges, _ = split(Point(0, 0).buffer(8), [box(-20, -20, 20, 20)], narrow_only=False)
assert len(bridges) == 1
# Angles are CCW from +X, in [0, pi).
for deg in (0, 30, 90, 150):
    e = mm(affinity.rotate(box(-10, -0.5, 10, 0.5), deg))
    got = math.degrees(fsb._bounding_rect(e, 0.01 * MM)[0])
    assert min(abs(got - deg), 180 - abs(got - deg)) < 0.1, (deg, got)
# Broken config falls back to defaults.
assert fsb._merge_config('{"narrow_only": 1, "anchor_lines": "x", "min_area_mm2": -1}') == fsb._DEFAULTS
assert fsb._merge_config("nope") == fsb._DEFAULTS
print("all offline checks passed")
