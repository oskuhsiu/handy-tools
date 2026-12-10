---
name: figma-to-android
description: |
  Convert Figma frames (exported by the Figma to Android Exporter plugin) into
  Android ConstraintLayout XML, shape drawables, exported PNG assets, and a
  preview render — suitable for dropping into an Android app's res/ tree.
  TRIGGER: user provides a Figma plugin export JSON file and wants Android
  layout code, or asks to "convert Figma to Android", "generate
  ConstraintLayout from Figma", or "turn a figma frame into Android XML".
  Example prompts: "Convert this Figma export: ~/Downloads/figma_export.json",
  "Turn body_composition.json into Android XML at 411dp", "Generate the
  layout + drawables for the detail page from this Figma JSON".
  NOT for: iOS / SwiftUI output, Figma REST API pulls (plugin-export only),
  Jetpack Compose (emits classic XML ConstraintLayout), or image-only export.
---

# Figma to Android XML Conversion

Convert Figma frame designs into Android ConstraintLayout XML,
drawable shape resources, and exported PNG image assets from a plugin-exported JSON file.

## Prerequisites

- Plugin export JSON file (exported from the Figma to Android Exporter plugin)
- Python 3.11+

## Locate Skill Scripts

Determine where the skill's `script/` directory lives:

```bash
# Explicit override, then project/global Codex, repository, Claude compatibility.
SKILL_SCRIPT_DIR=""
if [ -n "${FIGMA_SKILL_DIR:-}" ]; then
  SKILL_SCRIPT_DIR="$FIGMA_SKILL_DIR/script"
else
  for cand in \
    "$PWD/.agents/skills/figma-to-android/script" \
    "$HOME/.agents/skills/figma-to-android/script" \
    "$PWD/skills/figma-to-android/script" \
    "$HOME/.claude/skills/figma-to-android/script"; do
    if [ -f "$cand/figma_utils.py" ]; then
      SKILL_SCRIPT_DIR="$cand"
      break
    fi
  done
fi
if [ -z "$SKILL_SCRIPT_DIR" ]; then
  echo "ERROR: Cannot locate scripts. Run from project root or set FIGMA_SKILL_DIR."
  exit 1
fi

# Validate required scripts exist
REQUIRED_SCRIPTS=("import_plugin_data.py" "convert_to_android.py" "figma_utils.py" "render_preview.py")
for script in "${REQUIRED_SCRIPTS[@]}"; do
  if [ ! -f "$SKILL_SCRIPT_DIR/$script" ]; then
    echo "ERROR: Missing required script: $SKILL_SCRIPT_DIR/$script"
    exit 1
  fi
done
```

## Ensure Python venv

The venv is created **in the user's current working directory**, not inside the skill.
This keeps each project's dependencies isolated.

```bash
# Guard: refuse to run from anywhere inside the skill repo itself — .venv/
# and output/ must land in the user's project, not pollute the skill repo.
# Walk up from cwd looking for the skill repo's marker (figma-plugin/manifest.json
# alongside skills/figma-to-android/SKILL.md is unique to this repo).
_d="$(pwd)"
while [ "$_d" != "/" ]; do
  if [ -f "$_d/skills/figma-to-android/SKILL.md" ] && [ -f "$_d/figma-plugin/manifest.json" ]; then
    echo "ERROR: cwd ($(pwd)) is inside the figma-skill repo at $_d."
    echo "       cd to your own project directory first so .venv/ and output/ land there."
    exit 1
  fi
  _d="$(dirname "$_d")"
done

VENV_DIR="$(pwd)/.venv"

if [ ! -d "$VENV_DIR" ]; then
  echo "No .venv found in $(pwd). Setting up Python environment..."
  # Read the venv setup reference for full instructions
  # Location: <SKILL_ROOT>/references/venv-guide.md
  python3 -m venv "$VENV_DIR"
  source "$VENV_DIR/bin/activate"
  pip install -q -r "$SKILL_SCRIPT_DIR/requirements.txt"
  echo "venv created at $VENV_DIR"
else
  source "$VENV_DIR/bin/activate"
fi
```

If the venv setup fails or the user needs more details, read the reference:
[venv-guide.md](references/venv-guide.md)

## Pipeline (run in order)

### Step Gates

Between pipeline steps, verify each gate before proceeding. A failed gate means the previous step didn't produce what later steps assume:

| After step | Gate | Fails when |
|------------|------|------------|
| 1 Import | `$OUT_DIR/figma_data.json` parses; `$OUT_DIR/drawable-export/` non-empty if plugin had images; `$OUT_DIR/image_manifest.json` exists | Malformed input, missing required PNG, invalid image, or write-permission issue |
| 2 Device detect (RECOMMENDED) | `$BASE_WIDTH` is a positive int within 200-720 dp — either from `wm size`/`wm density` or the 360 default | Both device query *and* the 360 fallback fail (e.g., shell injects a non-numeric `$BASE_WIDTH`) — this gate never fails purely because no device is connected; disconnect just means you fall through to 360 |
| 3 Convert | `$OUT_DIR/layout/*.xml` has at least 1 file; `$OUT_DIR/layout_meta.json` exists; stderr scale factor line matches intent | Wrong `--base-width`, missing required fields in figma_data.json, or no selectable top-level node |
| 4 Render preview | `$OUT_DIR/preview.png` exists and has non-zero size | Pillow can't resolve a drawable referenced from XML (see Troubleshooting) |
| 5 Validate | When rendered, inspect `preview.png` against the corresponding approved design region, accounting for excluded chrome; every `@drawable/name` in XML has a matching file in `drawable/*.xml` or `drawable-export/*.png` | Renamed drawables, skipped nodes, or stale OUT_DIR (see Troubleshooting) |

If a gate fails, repair the failed stage before relying on its outputs. Report unresolved visual differences; static inspection alone cannot certify Android conformance.


### Output Directory Convention

All outputs go into a **frame-named subdirectory** to keep conversion artifacts together; pass explicit paths to later testing:

```
output/{frame_name}/
```

Where `{frame_name}` is the sanitized Figma frame name, falling back to a
datetime string. Determine `OUT_DIR` once at the start of the pipeline:

```bash
# Derive frame name from the plugin JSON (safe for filenames):
FRAME_NAME=$(python3 -c "
import json, re, sys
d = json.load(open('<PATH_TO_PLUGIN_JSON>'))
name = (d.get('frame', {}).get('name')
        or next(iter(d.get('nodes', {}).values()), {}).get('document', {}).get('name')
        or '')
print(re.sub(r'[^A-Za-z0-9_]+', '_', name).strip('_') or '')
")
[ -z "$FRAME_NAME" ] && FRAME_NAME=$(date +%Y-%m-%d_%H%M)
OUT_DIR="output/$FRAME_NAME"
mkdir -p "$OUT_DIR"
```

All subsequent steps write to `$OUT_DIR/`.

Step types (use to decide when to skip):

- **REQUIRED** — pipeline breaks without it. Steps 1 and 3.
- **RECOMMENDED** — skip only if you know the answer. Step 2 (device dp width).
- **OPTIONAL** — skip to move faster; downstream may degrade. Step 4 (preview render), Step 6 (manual refinement), Step 7 (on-device preview).
- **VALIDATION** — no artefact produced; just a check. Step 5.

The Pipeline order below is labelled with these types in the section headers.

### 1. Import Plugin Data + Extract Images (REQUIRED)
```bash
python3 "$SKILL_SCRIPT_DIR/import_plugin_data.py" "<PATH_TO_PLUGIN_JSON>" \
    --output "$OUT_DIR/figma_data.json" \
    --image-dir "$OUT_DIR/drawable-export"
```

If the plugin JSON includes `_frameScreenshot` (plugin v2+), `import_plugin_data.py`
also writes `$OUT_DIR/figma_screenshot.png`. Without that optional field it clears
the reserved old screenshot. Required PNGs are validated with Pillow before any
output is published; missing/corrupt images fail import. Orphan drawable files are
not deleted, so use a fresh output directory for unrelated frames.
- Reads plugin-exported JSON (from Figma to Android Exporter plugin)
- Extracts embedded base64 PNG images to `drawable-export/`
  - Images are at the plugin's export scale (default 2x Figma coords, NOT a specific Android density)
  - Resize to your target density bucket before integrating into an Android project
- Classifies nodes via shared `figma_utils.py`
  - `image_group` nodes (groups with only shapes, no text) are exported as a single composite PNG
- Saves cleaned `figma_data.json` (REST API compatible format)
- Generates `image_manifest.json` mapping drawable names to node IDs

### 2. Detect Target Device (RECOMMENDED)

If a device is connected, query its dp width for accurate conversion:
```bash
BASE_WIDTH=$(python3 -c "
import subprocess, re
out = subprocess.run(['adb', 'shell', 'wm', 'size'], capture_output=True, text=True).stdout
w = int(re.search(r'(\d+)x', out).group(1))
out = subprocess.run(['adb', 'shell', 'wm', 'density'], capture_output=True, text=True).stdout
d = int(re.search(r'(\d+)', out.split(':')[-1]).group(1))
print(round(w / (d / 160)))
")
echo "Device dp width: ${BASE_WIDTH}dp"
```
If no device is available, use 360 (most common) or 411 (Pixel-class).

### 3. Convert to Android XML (REQUIRED)
```bash
python3 "$SKILL_SCRIPT_DIR/convert_to_android.py" "$OUT_DIR/figma_data.json" \
    --output-dir "$OUT_DIR" \
    --base-width "${BASE_WIDTH:-360}"
```
- Auto-detects scale factor: `frame_width / base_width_dp`
- Excludes status bar and action bar by default (system-managed on Android)
- Generates `layout_meta.json` describing frame scale and excluded chrome for integration
- Generates flat ConstraintLayout with percentage-based guidelines
- Generates shape drawable XMLs (gradients, rounded corners, strokes)

**Options:**

| Flag | Default | When to change |
|------|---------|----------------|
| `--node-id <ID>` | auto-detected if single top-level node | Plugin JSON has multiple nodes and you want a specific one |
| `--base-width <N>` | 360 (dp) | **Required to match device dp width** — compute as `px / (dpi/160)`. Common devices: Pixel 360dp, Pixel Pro 411dp, Galaxy S24 384dp. Wrong value → every sp/dp/corner is off |
| `--include-statusbar` | off | You want Figma's status bar mockup rendered (otherwise Android OS supplies it) |
| `--include-actionbar` | off | The design has a custom app/tab bar that isn't a real Android ActionBar |

Scale factor derivation check: after the run, the first line of stderr reports `Frame: WxH → WdpXHdp (scale: Nx)`. Verify `N = frame_width_px / base_width_dp`; if this doesn't match what you intended, re-run with the correct `--base-width`. The `<12sp` warning block is a strong signal the scale factor is off.

Native conversion preserves root gradients with an inset when top chrome is
removed. Keeping the status bar while excluding the toolbar preserves the viewport
and leaves the toolbar coordinate gap. Negative positions use signed dp offsets;
these offsets do not scale proportionally when the layout is resized. Flattened
ancestor opacity is multiplied into children, an approximation for overlapping
siblings in a translucent group. Elliptical/skewed radial gradients cannot be
represented by Android's circular radial drawable and fail conversion; rasterize
the affected design node before export or simplify it explicitly.

### 4. Render Preview (OPTIONAL)

Use the converter's content dimensions. This respects `--base-width` and excluded
chrome; device system bars must be handled by the actual Android integration.

```bash
PREVIEW_DIMS=$(python3 - "$OUT_DIR/layout_meta.json" <<'PYMETA'
import json, sys
m = json.load(open(sys.argv[1]))
f = m["frame"]
print(round(f["width_dp"]), round((f["height_px"] - m["content_top_px"]) / f["scale"]))
PYMETA
) || exit 1
read PREVIEW_W PREVIEW_H <<<"$PREVIEW_DIMS"
python3 "$SKILL_SCRIPT_DIR/render_preview.py" "$OUT_DIR"/layout/*.xml \
    -o "$OUT_DIR/preview.png" \
    --width "$PREVIEW_W" --height "$PREVIEW_H" --scale 3 \
    --drawable-dir "$OUT_DIR/drawable/" \
    --image-dir "$OUT_DIR/drawable-export/"
```

Pillow renders gradients, alpha, image fit and bounded text as a static approximation.
Android font metrics, text layout and effects still need runtime verification.

### 5. Validate (VALIDATION)
- If preview was requested, open `$OUT_DIR/preview.png` and compare with the approved design; otherwise report static preview as unperformed.
- Check that all `@drawable/` references in XML have matching XML in `$OUT_DIR/drawable/` or PNG in `$OUT_DIR/drawable-export/`

### 6. Refinement (OPTIONAL, manual)
- Rename generic IDs to meaningful names (e.g., `tv_title_562_1234` -> `tv_title`)
- Add `contentDescription` to ImageViews for accessibility
- Wrap in ScrollView if content exceeds viewport height
- Adjust font families if the design uses custom fonts

### 7. Device Preview and Testing (when requested)

Main integrates the generated resources into the authorized Android app or an
existing project preview target, checks ConstraintLayout and density handling,
and builds that target. This repository supplies no standalone preview APK builder.
If no suitable project/build target was provided, report that missing prerequisite;
conversion and static preview can still complete.

For an authorized device run, Main delegates the current `android-feature-test`
and `visual-compare` workflow to an independent `android-feature-tester`. Supply
explicit package, APK/build identity, serial, entry route, acceptance criteria,
approved reference path, skill paths and shared lease lock root. Use the actual
app screenshot for conformance; generated `preview.png` is implementation evidence,
not an independent design reference. Reuse existing authorization for testing.

## How to Get the Plugin Export JSON

1. Install the plugin in Figma: Plugins > Development > Import plugin from manifest
   (point to `figma-plugin/manifest.json` in this repo)
2. In Figma, select the frame you want to convert
3. Run: Plugins > Figma to Android Exporter > Export Selected Frame
4. Click "Save JSON" to download the export file
5. Provide the file path to this skill

## Node Classification (figma_utils.py)

| Figma Node | Classification | Android Output |
|---|---|---|
| TEXT | text | TextView |
| VECTOR, ELLIPSE, LINE, etc. | image | ImageView + exported PNG |
| GROUP/FRAME with only shapes (no text) | image_group | Single ImageView + single PNG |
| RECTANGLE or empty FRAME/COMPONENT/INSTANCE with fills or strokes | background | View + shape drawable |
| RECTANGLE with fills + text children | container | View bg + recurse children |
| GROUP with text descendants | container | Recurse into children |
| Raster nodes with zero geometric width/height | image | Uses exported render bounds when available |

## Scale Factor
`scale = figma_frame_width / base_width_dp` (default base width: 360dp)
- Font: `sp = figma_fontSize / scale`
- Corner radius: `dp = figma_cornerRadius / scale`
- Stroke: `dp = figma_strokeWeight / scale`

## Output Structure
```
output/{frame_name}/
├── layout/*.xml           # ConstraintLayout XMLs
├── drawable/*.xml         # Shape drawables (gradients, borders, rounded rects)
├── drawable-export/*.png  # Exported images (at plugin export scale, not a specific density)
├── figma_data.json        # Cleaned node data (REST API compatible)
├── image_manifest.json    # Drawable name -> node ID mapping
├── figma_screenshot.png   # Plugin v2+ full-frame export (if available)
└── preview.png            # Visual preview for validation
```

## Troubleshooting
- **Missing seekbar/progress**: Check if elements have `height=0` with `strokeWeight>0` — these are stroked lines.
- **Wrong text sizes / drift on long text**: Verify scale factor (`frame_width / base_width_dp`, default 360). A `convert_to_android.py` warning listing many `fontSize<12sp` lines usually means the scale factor is wrong (frame is wider/narrower than you think) — re-run with `--base-width` matching the device.
- **Image not in preview**: Confirm drawable name in XML matches PNG filename in `drawable-export/`; names are sanitised via `figma_utils.nodeToDrawableName`.
- **`preview.png` missing**: Run step 4 when a static preview is needed. For design conformance, pass an approved design and actual app screenshot explicitly to visual-compare.
- **Stale artefacts after re-run (old XML, wrong images)**: Reusing the same `OUT_DIR` across different frames or scales leaves stale `layout/*.xml` and `drawable/*.xml` files. Prefer a fresh `OUT_DIR` for each conversion. Remove old output only after checking it contains disposable generated files. `import_plugin_data.py` overwrites `figma_data.json` and `image_manifest.json` but does not clean orphan drawables.
- **Frame name collision across pages**: Two Figma frames named "Home" both sanitise to `Home`. Disambiguate by renaming in Figma before export, or set `OUT_DIR` explicitly rather than relying on the derivation.
- **Large JSON file**: Normal for frames with many images. Base64 encoding adds ~33% overhead.
- **venv not found**: The skill expects `.venv/` in the user's current working directory. Run the venv setup or read `references/venv-guide.md`.

## References

Bundled in `references/`:

| File | What's in it | When to open |
|------|--------------|--------------|
| `references/venv-guide.md` | Python venv bootstrap, requirements.txt contents, troubleshooting Pillow installation | First run, or `ModuleNotFoundError` during import/convert |

For device testing, use the available `android-feature-test` and `visual-compare`
skills with explicit artifact paths as described in step 7. These are optional
for conversion; no downstream tool discovers files merely from the frame name.
