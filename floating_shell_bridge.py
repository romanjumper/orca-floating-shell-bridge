# /// script
# requires-python = ">=3.12"
#
# [tool.orcaslicer.plugin]
# name = "Floating Shell Bridge"
# description = "Prints internal solid infill strips lying over sparse infill as internal bridge (speed, fan and flow). Limits: straight bridge lines, not concentric loops; bridge flow, thicker with Thick internal bridges on; strips under two lines wide stay solid where no bridge line would land on them; only runs when infill preparation is recalculated."
# author = "Local"
# version = "0.1.0"
# ///
"""Floating Shell Bridge - a SlicingPipeline plugin for OrcaSlicer 2.5.x.

"Ensure vertical shell thickness" adds narrow internal solid infill under sloped
tops. Where it lies over sparse infill it sags, and Orca's own bridge detection
drops strips this narrow. At Step.posPrepareInfill (after Orca's bridge detection,
before infill is generated) this plugin turns those parts into internal bridges.

Known limits:
- Line style: straight bridge lines, not concentric loops. Curved strips are cut into short
  straight sections.
- Coverage: OrcaSlicer places internal bridge lines on one grid per object. A strip under two
  lines wide can fall between them, and would then print nothing, so it stays solid infill.
- Flow: bridge flow is used, so lines are thicker with "Thick internal bridges" on.
- Re-slicing: the hook only runs when posPrepareInfill is recalculated.
"""
import json
import math
import time

import orca

_DEFAULTS = {
    "narrow_only": True,
    "narrow_width_lines": 3,
    "anchor_lines": 1,
    "min_area_mm2": 0.2,
    "bridge_direction": "along_strip",
    "log_stats": True,
}

_AREA_TOLERANCE_MM2 = 0.001
_AREA_TOLERANCE_REL = 0.0001
# Share of its bounding rectangle a section must fill to count as straight.
_STRAIGHT_FILL = 0.75
# Share of a section's area its bridge lines must fill for it to be converted. A strip just under
# two lines wide holds one line, so half is the least a properly filled strip can reach.
_MIN_COVERAGE = 0.5
# Half the thickness, in scaled units, of the rectangles standing in for lines.
_HAIR = 1000


def _merge_config(text):
    """Stored config over defaults; badly typed values fall back to the default."""
    try:
        stored = json.loads(text)
    except (TypeError, ValueError):
        stored = {}
    if not isinstance(stored, dict):
        stored = {}
    cfg = dict(_DEFAULTS)
    for key in ("narrow_only", "log_stats"):
        if isinstance(stored.get(key), bool):
            cfg[key] = stored[key]
    for key in ("narrow_width_lines", "anchor_lines", "min_area_mm2"):
        value = stored.get(key)
        if (isinstance(value, (int, float)) and not isinstance(value, bool)
                and math.isfinite(value) and value >= 0):
            cfg[key] = value
    if stored.get("bridge_direction") in ("along_strip", "orca_default"):
        cfg["bridge_direction"] = stored["bridge_direction"]
    return cfg


# --- line width and spacing, as PrintRegion::flow() and Flow.cpp compute them ---

def _nozzle_diameter(ctx, region):
    nozzles = [float(v) for v in (ctx.config_value("nozzle_diameter") or "0.4").split(",")]
    index = int(region.config_value("internal_solid_filament_id") or 1) - 1
    if len(nozzles) > 1:
        # Bambu multi-nozzle printers map filaments to nozzles. Elsewhere the map is 1:1 or absent.
        fmap = (ctx.config_value("filament_map") or "").split(",")
        if (ctx.config_value("printer_model") or "").startswith("Bambu Lab") and 0 <= index < len(fmap):
            index = int(fmap[index]) - 1
    return nozzles[index] if 0 <= index < len(nozzles) else nozzles[0]


def _unpredictable(region, cfg):
    """Why bridge line positions cannot be predicted for this region, or None."""
    if region.config_value("separated_infills") == "1":
        return "region skipped: separated infills moves the line grid to an origin plugins cannot read"
    if cfg["bridge_direction"] == "orca_default" and (
            region.config_value("solid_infill_rotate_template")
            or region.config_value("align_infill_direction_to_model") == "1"):
        return "region skipped: orca_default needs a fixed solid infill direction"
    return None


def _width_mm(text, nozzle):
    text = (text or "0").strip()
    if text.endswith("%"):
        return float(text[:-1]) * 0.01 * nozzle
    return float(text)


def _line_sizes(ctx, region, height):
    """Internal solid infill width and spacing, and internal bridge spacing, in mm."""
    nozzle = _nozzle_diameter(ctx, region)
    width = _width_mm(region.config_value("internal_solid_infill_line_width"), nozzle)
    if width <= 0:
        width = _width_mm(ctx.object.config_value("line_width"), nozzle)
    if width <= 0:
        width = 1.125 * nozzle
    rounding = height * (1.0 - 0.25 * math.pi)

    # LayerRegion::bridging_flow()
    bridge_width = _width_mm(region.config_value("bridge_line_width"), nozzle)
    if ctx.object.config_value("thick_internal_bridges") == "1":
        ratio = float(region.config_value("bridge_flow") or 1)
        bridge_spacing = (bridge_width or nozzle) * math.sqrt(ratio if ratio > 0 else 1) + 0.05
    else:
        bridge_spacing = (bridge_width or width) - rounding
    return width, width - rounding, bridge_spacing


# --- geometry on lists of ExPolygon ---

def _bbox(expoly):
    points = expoly.contour.points
    xs = [p.x for p in points]
    ys = [p.y for p in points]
    return min(xs), min(ys), max(xs), max(ys)


def _overlaps(a, b):
    return a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]


def _union(expolys):
    """Union of a list. The API only unites pairs, so merge pieces one at a time."""
    result = []                                    # disjoint (expoly, bbox)
    for expoly in expolys:
        pending = expoly
        box = _bbox(pending)
        apart = []
        for other, other_box in result:
            if _overlaps(box, other_box):
                merged = pending.union_ex(other)
                if len(merged) == 1:
                    pending = merged[0]
                    box = _bbox(pending)
                    continue
            apart.append((other, other_box))
        apart.append((pending, box))
        result = apart
    return [e for e, _ in result]


def _subtract(expolys, cutters):
    for cutter in cutters:
        expolys = [piece for e in expolys for piece in e.diff_ex(cutter)]
    return expolys


def _area(expolys):
    return sum(e.area() for e in expolys)


def _opened(expoly, radius):
    """The parts of `expoly` at least 2 * radius wide."""
    return _union([piece for core in expoly.offset(-radius) for grown in core.offset(radius)
                   for piece in grown.intersection_ex(expoly)])


def _bounding_rect(expoly, tolerance):
    """Minimum-area bounding rectangle: (angle of the long side in [0, pi), long, short, centre)."""
    simple = expoly.simplify(tolerance) or [expoly]
    pts = sorted({(p.x, p.y) for e in simple for p in e.contour.points})

    def half(points):
        hull = []
        for p in points:
            while len(hull) >= 2 and ((hull[-1][0] - hull[-2][0]) * (p[1] - hull[-2][1])
                                      - (hull[-1][1] - hull[-2][1]) * (p[0] - hull[-2][0])) <= 0:
                hull.pop()
            hull.append(p)
        return hull[:-1]

    hull = half(pts) + half(pts[::-1])
    best = None
    for i, a in enumerate(hull):
        b = hull[(i + 1) % len(hull)]
        length = math.hypot(b[0] - a[0], b[1] - a[1])
        if length == 0:
            continue
        ux, uy = (b[0] - a[0]) / length, (b[1] - a[1]) / length
        along = [p[0] * ux + p[1] * uy for p in hull]
        across = [p[1] * ux - p[0] * uy for p in hull]
        w, h = max(along) - min(along), max(across) - min(across)
        if best is None or w * h < best[0]:
            u, v = (max(along) + min(along)) / 2, (max(across) + min(across)) / 2
            angle = math.atan2(uy, ux) + (0 if w >= h else math.pi / 2)
            best = (w * h, angle, max(w, h), min(w, h), (u * ux - v * uy, u * uy + v * ux))
    if best is None:
        return None
    angle = best[1] % math.pi
    return (0.0 if math.pi - angle < 1e-9 else angle), best[2], best[3], best[4]


def _slab(cx, cy, angle, along, across):
    """Rectangle spanning the given (low, high) ranges along and across `angle`, about a centre."""
    ux, uy = math.cos(angle), math.sin(angle)
    ring = orca.host.Polygon()
    for a, c in ((along[0], across[0]), (along[1], across[0]), (along[1], across[1]), (along[0], across[1])):
        ring.append(orca.host.Point(int(round(cx + a * ux - c * uy)), int(round(cy + a * uy + c * ux))))
    return orca.host.ExPolygon(ring)


class _BridgeLines:
    """Predicts which bridge lines OrcaSlicer will print in a piece.

    Internal bridges are filled with dont_adjust set (Fill.cpp, Layer::make_fills), so
    FillRectilinear::fill_surface_by_lines() does not fit lines to the piece. It takes them from
    one grid through the centre of the object, and prints a line only where it also crosses the
    contour shrunk by half a spacing. A strip one or two lines wide can miss the grid entirely.
    """

    def __init__(self, bounds, spacing, density):
        self.centre = ((bounds[0] + bounds[2]) / 2, (bounds[1] + bounds[3]) / 2)
        self.spacing = spacing
        self.pitch = int(spacing / density)
        self.shift = self.pitch / 2 if density > 0.9999 else 0.0

    def coverage(self, expoly, angle):
        """Share of the piece's area filled by lines running along `angle`."""
        core = expoly.offset(-int(math.ceil(self.spacing * 0.502)))
        if not core:
            return 0.0
        cx, cy = self.centre
        ux, uy = math.cos(angle), math.sin(angle)
        points = [(p.x - cx, p.y - cy) for p in expoly.contour.points]
        along = [x * ux + y * uy for x, y in points]
        across = [y * ux - x * uy for x, y in points]
        reach = (min(along) - 1000, max(along) + 1000)
        printed = 0.0
        for k in range(math.ceil((min(across) - self.shift) / self.pitch),
                       math.floor((max(across) - self.shift) / self.pitch) + 1):
            at = k * self.pitch + self.shift
            for run in expoly.intersection_ex(_slab(cx, cy, angle, reach, (at - _HAIR, at + _HAIR))):
                if any(c.intersection_ex(run) for c in core):
                    printed += run.area() / (2 * _HAIR)
        return printed * self.pitch / expoly.area()


def _straight_sections(expoly, width, bridge, tolerance):
    """Cut a strip into sections that straight bridge lines can follow and fill.

    Returns [(section, angle)]. A section is straight when it fills most of its bounding
    rectangle, so compact shapes such as discs are not cut. Sections the bridge filler would
    leave (nearly) empty are cut finer, and left out if that does not help.
    """
    todo, done = [expoly], []
    while todo:
        piece = todo.pop()
        rect = _bounding_rect(piece, tolerance)
        if rect is None:
            continue
        angle, length, breadth, (cx, cy) = rect
        short = length <= 4 * width
        if ((short or piece.area() >= _STRAIGHT_FILL * length * breadth)
                and bridge.coverage(piece, angle) >= _MIN_COVERAGE):
            done.append((piece, angle))
        elif not short:
            side = _slab(cx, cy, angle, (0, 2 * length), (-2 * length, 2 * length))
            todo += piece.intersection_ex(side) + piece.diff_ex(side)
    return done


def _split(expoly, sparse, width, spacing, bridge, default_angle, cfg, unit):
    """Split one solid surface. Returns ([(bridge, angle)], solids), or None to leave it alone.

    Lengths are scaled integers except `unit`, the size of one scaled unit in mm.
    """
    if cfg["narrow_only"] and expoly.offset(-int(round(cfg["narrow_width_lines"] * spacing / 2))):
        return None

    box = _bbox(expoly)
    overlap = _union([piece for other, other_box in sparse if _overlaps(box, other_box)
                      for piece in expoly.intersection_ex(other)])
    min_area = cfg["min_area_mm2"] / (unit * unit)
    overlap = [e for e in overlap if e.area() >= min_area]
    if not overlap:
        return None

    anchor = int(round(cfg["anchor_lines"] * width))
    if anchor > 0:
        overlap = _union([piece for e in overlap for grown in e.offset(anchor)
                          for piece in grown.intersection_ex(expoly)])

    # Leftover solid slivers under half a line wide would not print, so bridge them too.
    slivers = _subtract(_subtract([expoly], overlap),
                        [e for rest in _subtract([expoly], overlap) for e in _opened(rest, int(spacing / 4))])
    overlap = _union(overlap + slivers)

    # Bridge infill prints nothing where not even one line fits (FillRectilinear.cpp,
    # "Not a single infill line fits"). Keep those parts solid: they print as thin loops.
    overlap = [e for piece in overlap for e in _opened(piece, int(bridge.spacing * 0.51)) if e.area() >= min_area]
    if not overlap:
        return None
    if cfg["bridge_direction"] == "orca_default":
        # Orca turns the default direction by 90 degrees every other layer; both must print.
        sections = [(e, -1.0) for e in overlap
                    if min(bridge.coverage(e, default_angle + t) for t in (0, math.pi / 2)) >= _MIN_COVERAGE]
    else:
        sections = [s for e in overlap for s in _straight_sections(e, width, bridge, 0.05 / unit)]
    if not sections:
        return None
    return sections, _subtract([expoly], [e for e, _ in sections])


class FloatingShellBridge(orca.slicing.SlicingPipelineCapabilityBase):
    def get_name(self):
        return "Floating shell bridge"

    def get_default_config(self):
        return _DEFAULTS

    def execute(self, ctx):
        if ctx.step != orca.slicing.Step.posPrepareInfill or ctx.object is None:
            return orca.ExecutionResult.success()

        started = time.perf_counter()
        cfg = _merge_config(self.get_config())
        unit = orca.slicing.unscale(1)
        lines, warnings = [], []
        total = 0.0

        for layer in ctx.object.layers():
            if ctx.cancelled():
                break
            area = self._process_layer(ctx, layer, cfg, unit, warnings)
            if area > 0:
                total += area
                lines.append(f"z={layer.print_z:.2f}: {area:.2f}")

        out = []
        if cfg["log_stats"]:
            out.append(f"object {ctx.object.id()}: {total:.2f} mm2 to internal bridge on "
                       f"{len(lines)} layers in {time.perf_counter() - started:.2f} s")
            if lines:
                out.append("mm2 per layer: " + ", ".join(lines))
        out += ["WARNING " + w for w in warnings]
        return orca.ExecutionResult.success("; ".join(out))

    @staticmethod
    def _process_layer(ctx, layer, cfg, unit, warnings):
        """Convert one layer in place; returns the converted area in mm2."""
        types = orca.host.SurfaceType
        lower = layer.lower_layer
        if lower is None or not any(r.fill_surfaces.has(types.stInternalSolid) for r in layer.regions()):
            return 0.0

        sparse = []
        for region in lower.regions():
            if float((region.config_value("sparse_infill_density") or "0").rstrip("%")) >= 100:
                continue
            for surface in region.fill_surfaces.surfaces:
                if surface.surface_type in (types.stInternal, types.stInternalVoid):
                    sparse.append((surface.expolygon, _bbox(surface.expolygon)))
        if not sparse:
            return 0.0

        converted = 0.0
        for region in layer.regions():
            if not region.fill_surfaces.has(types.stInternalSolid):
                continue
            reason = _unpredictable(region, cfg)
            if reason:
                if reason not in warnings:
                    warnings.append(reason)
                continue
            width, spacing, bridge_spacing = (v / unit for v in _line_sizes(ctx, region, layer.height))
            density = float((ctx.object.config_value("internal_bridge_density") or "100").rstrip("%")) * 0.01
            bridge = _BridgeLines(ctx.object.bounding_box(), bridge_spacing, density)
            default_angle = math.radians(float(region.config_value("solid_infill_direction") or 0))
            rebuilt, changed = [], False
            for surface in region.fill_surfaces.surfaces:
                # Solid infill combined over several layers keeps its extra thickness, which
                # bridge flow would ignore, so leave it alone.
                split = None
                if surface.surface_type == types.stInternalSolid and surface.thickness <= layer.height + 1e-6:
                    split = _split(surface.expolygon, sparse, width, spacing, bridge,
                                   default_angle, cfg, unit)
                if split is not None:
                    bridges, solids = split
                    before, after = surface.area(), _area(e for e, _ in bridges) + _area(solids)
                    tolerance = max(_AREA_TOLERANCE_MM2 / (unit * unit), before * _AREA_TOLERANCE_REL)
                    if abs(before - after) > tolerance:
                        warnings.append(f"z={layer.print_z:.2f}: pieces cover {after * unit * unit:.4f} mm2 of "
                                        f"{before * unit * unit:.4f} mm2, surface left unchanged")
                        split = None
                if split is None:
                    rebuilt.append(surface)         # copied whole by set(), hidden fields included
                    continue

                changed = True
                pieces = ([(types.stInternalBridge, e, angle) for e, angle in bridges]
                          + [(types.stInternalSolid, e, surface.bridge_angle) for e in solids])
                for kind, piece, angle in pieces:
                    new = orca.host.Surface(kind, piece)
                    new.thickness = surface.thickness
                    new.extra_perimeters = surface.extra_perimeters
                    new.bridge_angle = angle
                    rebuilt.append(new)
                converted += _area(e for e, _ in bridges) * unit * unit
            if changed:
                region.fill_surfaces.set(rebuilt)   # invalidates every Surface reference above
        return converted


@orca.plugin
class FloatingShellBridgePackage(orca.base):
    def register_capabilities(self):
        orca.register_capability(FloatingShellBridge)
