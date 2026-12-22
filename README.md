# Floating Shell Bridge

OrcaSlicer 2.5.x SlicingPipeline plugin. It prints the parts of internal solid infill that lie over
sparse infill as internal bridge, so they get internal bridge speed, fan and flow. Tested by slicing
with 2.5.4; not yet checked on a real print.

## Install

1. File > Plugins, install `floating_shell_bridge.py`, and enable it.
2. In the print profile, select "Floating shell bridge" under **Slicing Pipeline Plugin**.
3. Slice. "Internal Bridge" in the preview shows the converted strips.

Settings are edited in the Plugins dialog. Plugins only run in the app, not in command line slicing.

## Settings

| Setting | Default | Meaning |
|---|---|---|
| `narrow_only` | true | Only convert solid areas narrower than `narrow_width_lines`. Set to false for shallow slopes, where the solid area is wider. |
| `narrow_width_lines` | 3 | Width limit, in solid infill line spacings. |
| `anchor_lines` | 1 | How far each bridge reaches onto supported material, in line widths. |
| `min_area_mm2` | 0.2 | Ignore smaller overlaps. |
| `bridge_direction` | `along_strip` | `orca_default` uses the solid infill direction; lines then cross curved strips. |
| `log_stats` | true | Log the converted area per layer and in total (app log, info level). |

## Screenshots

Plugin off on the left, on on the right. The cube uses `narrow_only` = false.

Toolpaths of one layer (purple: internal solid infill, blue: internal bridge):

![Cube with a 15 degree top, toolpaths](screenshots/toolpath_cube15.png)
![Half-sphere, toolpaths](screenshots/toolpath_hemisphere.png)
![Cone, toolpaths](screenshots/toolpath_cone.png)

OrcaSlicer preview, line type above and speed below:

![Cube with a 15 degree top, preview](screenshots/preview_cube15.png)
![Half-sphere, preview](screenshots/preview_hemisphere.png)
![Cone, preview](screenshots/preview_cone.png)

## Limits

- Straight bridge lines, not concentric loops. Curved strips are cut into short straight sections.
- OrcaSlicer puts internal bridge lines on one grid per object. Strips under two lines wide that
  fall between grid lines stay solid infill, because as a bridge they would print nothing.
- Bridge flow is used. With "Thick internal bridges" on, single-line strips get up to about 1.7
  times the material.
- Regions with "Separated infills" on are skipped.
- The hook only runs when infill preparation is recalculated.

## Test

`uv run --no-project --with shapely python tests/test_offline.py`
