---
name: figma-to-android-v2
description: >-
  Convert a Figma to Android Exporter plugin JSON into classic Android
  ConstraintLayout XML, drawable resources, and PNG assets. Use when a user
  supplies a plugin export and requests Android XML or conversion validation.
  Handles plugin-exported data, rather than Figma REST API retrieval, Jetpack
  Compose, or iOS output.
---

# Figma to Android XML v2

## 1. Establish the conversion contract

Identify the plugin JSON, selected frame, output directory, target content width
in dp, and requested evidence: resources, static preview, or native comparison.
A versioned batch export processes every frame into its own output subdirectory.
Use `--node-id` to select one frame, or to disambiguate a legacy multi-root export.

Use the consuming app's measured content viewport or the caller's specified
width. Physical display pixels divided by density are only an estimate: window
insets, orientation, split screen, and app constraints can change content width.
The converter defaults to 360dp; when the target is unknown, label that choice as
an assumption rather than a measured device property. Record font scale and
system/app chrome policy for native comparisons.

For design fidelity, use the Figma reference belonging to the selected export.
Compare the current app capture directly with that reference. Include an older
skill or app version only when the caller requests a regression comparison.
Record permitted font substitutions as part of the conversion contract.

Establish these checks before conversion:

- **Content:** preserve all visible text, punctuation, line breaks, icons, and
  meaningful images. Confirm full text survives export, XML encoding, and native
  layout; truncation must follow the design's explicit behavior.
- **Geometry:** preserve placement, size, rotation, transform origin, clipping,
  layering, and the relationship to excluded chrome. Compare corresponding
  content regions using the declared scale.
- **Typography:** retain font family/style/weight, size, alignment, line height,
  spacing, and auto-size/wrapping behavior. Map design fonts to available Android
  fonts explicitly when available; otherwise retain native text with a declared
  fallback and validate its visible effect without waiting for font files.
- **Assets:** preserve image content, aspect ratio, crop, transparency, effects,
  and render bounds. Each resource reference must resolve to its intended asset.

These are outcome checks, not a claim that every Figma property has a native XML
representation. When a material difference appears, correct the export,
conversion, resource, or integration responsible and repeat the affected checks.
Use raster assets for explicit static artwork and unsupported geometry covered
by the export policy. Valid text styling remains native with declared
approximations, preserving dynamic content and accessibility. Report remaining
issues with the completed artifacts. A known visual mismatch
cannot receive fidelity PASS. Missing font files follow the nonblocking font
workflow below and never prevent generation or available native checks.

## 2. Prepare scripts and isolated output

Resolve `SKILL_ROOT` to the directory containing this file, or the caller's
`FIGMA_SKILL_DIR` override. Set the paths below to actual locations. Work in the
consuming project's workspace or a temporary conversion workspace, keeping
runtime environments and generated output separate from installed skill files.

```bash
SKILL_ROOT="<skill directory>"
SKILL_SCRIPT_DIR="${FIGMA_SKILL_DIR:-$SKILL_ROOT}/script"
INPUT_JSON="<plugin export JSON>"
OUT_DIR="<generated output directory for this conversion>"
BASE_WIDTH="<positive content width in dp>"
```

Use Python 3.11+ and a project environment with the dependencies in
`$SKILL_SCRIPT_DIR/requirements.txt`. For first setup or dependency errors, read
[the venv guide](references/venv-guide.md). Resolve each path before running the
commands. Keep source exports, mapping files, and manual app resources outside
the generated output set.

Inspect supplied font files and maps before the first conversion. When the
caller permits a substitute, map each source family/style to the actual verified
variant and pass that map with `--font-map` on the conversion command below.
Keep the source identity unchanged in the export; retain the actual font identity
and substitution authorization in companion evidence. See
[font acquisition](references/font-acquisition.md) for supplied files, open-font
lookup and requests for files or alternative-font permission.

## 3. Run the conversion pipeline

```bash
python3 "$SKILL_SCRIPT_DIR/convert.py" "$INPUT_JSON" \
    --output-dir "$OUT_DIR" \
    --base-width "$BASE_WIDTH"
```

This command validates the export, imports images, converts Android resources,
checks XML/drawable references, and renders a static preview using metadata
content dimensions. It stages the complete result before publishing. Read
`convert.py --help` for the installed interface:

| Option | Purpose |
|---|---|
| `--node-id <ID>` | Select one frame; legacy multi-root exports require selection. |
| `--base-width <dp>` | Set the target content width; default is 360dp. |
| `--font-map <JSON>` | Supply explicit family/style-to-font-file mappings. |
| `--component-map <JSON>` | Supply component, token, ID, and accessibility decisions. |
| `--include-statusbar` | Retain the design's status bar mockup. |
| `--include-actionbar` | Retain app/tab chrome that the default conversion excludes. |
| `--no-preview` | Generate resources without the static preview. |
| `--replace-generated` | Replace changed or missing manifest-owned files after preserving wanted edits. |

Choose chrome flags from the consuming app's layout contract, including custom
bars that belong in app content. Check `layout_meta.json` for the scale
(`frame_width / base_width_dp`), content origin, and dimensions. Small text
warnings are inspection cues; verify source typography and viewport measurements
before changing the scale.

Single-frame output is written directly under `OUT_DIR`; versioned batches use
stable `frame_<normalized_source_id>/` directories, including selected-frame
runs. Each frame includes cleaned `figma_data.json`, `image_manifest.json`,
`layout_meta.json`, generated `layout/`, `values/`, drawables/assets, font evidence,
and the preview when enabled. An embedded frame screenshot is retained as
`figma_screenshot.png`; verify its provenance before using it as a reference.
The root `conversion_report.json` records stages, frames, resources, node mappings,
and diagnostics. Read per-frame results as well as the overall process result.

`ownership_manifest.json` hashes the generated set. Reruns retire stale owned
files and preserve unrelated files. Modified or missing owned files cause a
conflict unless explicitly replaced; unowned path collisions always fail. Keep
manual changes in the consuming app or preserve them before replacement. A
failed run returns nonzero with a structured report on stderr; inspect its stage
and recovery status before retrying. Do not treat an older published result as
the failed run's output.

### Explicit fonts and integration mappings

Missing fonts stay as native `TextView` content by default. Use verified supplied
maps and already permitted substitutes first. Identify remaining unmapped or
unusable source families/styles, notify the user, and ask once for files or
preferred alternatives without waiting for a reply. Then follow
[font acquisition](references/font-acquisition.md): actively check trusted
upstream/catalog sources, download and verify matching fonts already covered
by applicable licenses for this copy and target use, preserve provenance, and
build an explicit font map. An official paid/subscription font without applicable
rights is `FOUND_LICENSE_REQUIRED`; report its URL/needed rights and continue
fallback without inferring a purchase or subscription. Personal-use/noncommercial-only fonts require explicit
confirmation of that font and restriction before any font-byte download;
unanswered confirmation uses native fallback immediately, never presumed
consent. A link alone is not acquisition. Use substitute families only when the user already permits
alternatives and label source-to-actual identity clearly.

If matching files, verified sources/licenses, downloads, or font inspection are
unavailable after bounded research, give a clear missing-file or license-required
notice and continue
with declared native fallback. Finish generation and available native checks
regardless of the reply or acquisition outcome, reporting residual issues at the
end. The agent performs acquisition in the caller's workspace; plugin and
converter remain offline and never select equivalent typefaces. Supplied usable
maps can be used directly; inspect unused/missing variants before acquiring more.

Every generated native TEXT node uses mandatory uniform AutoSize within a
finite source-local slot. Follow [layout safety](references/layout-safety.md)
for dynamic/internationalized text, fallback fonts and explicit slot/range
policies. Allocate attractive readable space through relations and layout;
prefer the source maximum when it fits rather than fixing the current value's
SP. Inspect native fit at the declared/measured target font scale and requested
locales; extra scales are exploratory unless requested. Keep full strings/raw
data/relative spans and honor explicit source truncation, without adding new
truncation as a workaround. Expand or reflow if minimum-size fit is unreadable.
XML flags alone do not establish runtime AutoSize or UI acceptance.

Missing fonts alone never trigger automatic rasterization. Valid unsupported text styles also remain
native with warnings rather than causing a hard conversion error. UPPER case
uses native `textAllCaps`; paragraph spacing is approximated through text/newlines;
mixed sizes use native relative-size spans with recorded ratio approximation,
while mixed families can use a base-font fallback. Basic bold/italic/color spans
and raw source runs remain intact. Relative sizes preserve native font scaling;
they do not establish exact per-run SP metrics. Inspect the recorded
approximation and visible result. Optional `reasonCode`/`decisionSource` fields
and diagnostics explain effective decisions, including a reported native
override of a known legacy automatic-style raster plan; the raw input remains
unchanged. Unsupported affine/geometry raster policy and explicit static-artwork
opt-in remain separate. Structural, UTF-16 coverage, or other invalid-data errors
still fail validation. Native dynamic text does not establish exact font/design
conformance.
Bundled fonts and native uniform AutoSize require API 26+; no AppCompat
backport is implied. Explicit fallback-weight attributes still need API 28+
where emitted. AutoSize uses fallback line spacing and omits fixed line
height that would defeat fitting, recording the approximation. Verify target
compatibility and native runtime sizing rather than assuming resources alone
establish typography conformance.

Use `--component-map` for explicit consuming-app decisions. The existing direct
single-frame object accepts `schemaVersion: 1` and the fields below. For distinct
per-frame decisions, use `{schemaVersion: 1, frames: {frameId: singleFrameMap}}`;
every requested frame needs an entry, including `{}` when unchanged.

| Field | Contract |
|---|---|
| `viewIds` | Source node ID to unique Android resource alias. |
| `components` | Rules with `match` containing one exact `nodeId`, `componentKey`, or `name`; `androidClass`; scalar `android:`/`app:` `attributes`; and `replaceSubtree: true`. |
| `tokens` | Bound variable ID to `{ "resource": "color_name", "value": "#RRGGBB" }`; `value` is optional and also accepts `#AARRGGBB`. |
| `contentDescriptions` | Source node ID to explicit accessibility text. |
| `decorativeNodeIds` | Source node IDs explicitly marked decorative. |
| `layoutSafety` | Explicit finite AutoSize slots/ranges, eligible vertical anchors and ordered sibling rows; legacy textSizeSp only caps the maximum. See [layout safety](references/layout-safety.md) for defaults, shape and runtime verification. |

A component rule replaces its entire subtree. Preserve required text, state, and
accessibility through the replacement and provide any referenced app resources
or custom classes. Rules cannot replace the root viewport or override generated
geometry, IDs, alpha, or Z order; `layoutSafety` is a separate bounded mechanism
for declared repairs. Conflicting/incompatible mappings fail rather
than guessing. Token mappings require the paint's actual bound variable ID;
matching a color or layer name does not establish token identity. For detailed
accepted classes/attributes or a validation error, inspect the installed
[converter's mapping validators](script/convert_to_android.py).

Generated IDs/layout names derive from source identity. Text and descriptions
use string resources, colors use color resources, and identical supported styles
are shared. Inspect `layout_meta.json` resource/component mappings and diagnostics
to trace output back to source nodes. Verify every referenced app resource during
integration; resource generation alone does not establish app behavior.

### Supported AutoLayout

Eligible horizontal/vertical `NO_WRAP` subtrees become native `LinearLayout`
islands with padding, gaps, MIN/CENTER/MAX alignment, fixed sizes, HUG content,
and FILL within finite parents. Primary-axis FILL siblings use equal weights.
AutoSize text uses finite source/override slots while preserving finite FILL
allocations, rather than intrinsic HUG text dimensions. The root remains a
viewport host. This is a bounded flow conversion rather than a complete Figma
layout engine.

Unsupported descendants make the whole affected island fall back to flat
positioning, with the failing node and reason in `layout_meta.json.auto_layout`.
Examples include grid/wrap, absolute flow children, space-between/baseline
alignment, min/max constraints, HUG/FILL cycles, non-flow nested containers,
transforms, and raster overflow beyond its logical flow footprint. Check each
fallback against the requested resizing behavior. A faithful fixed viewport
cannot establish responsive flow behavior; fix material differences and retest
required widths/font scales. Consult [the flow planner](script/auto_layout.py)
when diagnosing eligibility.

## 4. Inspect generated resources and preview

Confirm expected nodes and full text are represented and all required resources
resolve. Inspect report warnings and node mappings against the conversion
contract. A successful process exit establishes resource generation, not visual
conformance. Exported PNG scale is independent of Android density buckets;
choose a density policy explicitly and check native size, aspect ratio, and crop.

Open each generated `preview.png` and compare content, geometry, typography, and
assets with the corresponding design region. Inspect `preview.png.meta.json`
for approximate font sources, view bounds, font scale, and limitations. For a
separate static render, `render_preview.py --help` documents explicit layout,
viewport, resource-directory, and `--font-scale` arguments; use the declared
target scale. Keep diagnostic rerenders outside the manifest-owned output set.

Pillow approximates Android fonts, styled spans, flow measurement, and effects.
It renders the declared text size rather than Android's runtime AutoSize result.
For native fidelity, use actual captures and runtime sizing to choose text-slot
or font-size repairs.
Use it to locate defects and keep static results separate from native evidence.
Investigate missing/cropped content, incorrect transforms, and wrong image fit;
continue through the native checks when the acceptance criteria depend on them.

## 5. Validate on Android when required

Native verification is required when the user requests device/native fidelity,
when acceptance depends on Android rendering or behavior, or when a material
rendering uncertainty remains after static inspection. Reuse existing testing
authorization for the requested scope.

Integrate into the authorized app or an isolated preview target. Verify the
ConstraintLayout dependency, resource density policy, fonts, viewport, and
chrome handling, then build the target. A full toolkit checkout may include
`validation/android-preview/` and `validation/README.md`; use those instructions
when the harness is available. They are repository tools, not prerequisites of
an installed skill, and the harness does not prove consuming-app interactions.

Use the available `android-feature-test` and `visual-compare` workflows for
independent native testing. Supply explicit build/package identity, device or
emulator target, entry route, acceptance criteria, approved reference, viewport,
locale, and artifact paths. Compare an actual Android capture with the approved
design; the generated static preview is conversion evidence rather than an
independent design reference.

Inspect every requested screen/state. Record concrete expected/actual findings
for content, geometry, typography, and assets. Fix observed material differences,
rebuild, and retest actionable criteria and immediate neighbors. Keep reference
images and acceptance criteria stable during fixes. Continue native checks with
the declared font fallback when files or a reply are unavailable; report residual
font differences at the end without claiming exact typography conformance.
Apply the AutoSize/layout-safety checks above to full dynamic/localized text;
font unavailability does not waive readability, contour fit or native runtime
audit. Treat unrequested enlarged-scale checks as exploratory.
If a required input, build target, or test capability is unavailable, complete
independent checks and identify only the criteria that cannot be tested.

Use agreed tolerances and meaningful content regions. Pixel metrics can support
a review; a whole-image score cannot excuse missing text, clipped controls, or
an incorrect asset. Record any crop or coordinate transform used for comparison.

## 6. Deliver scoped results

Keep generated resources, metadata, reference provenance, logs, and available
preview/native evidence together. Report the chosen width/scale and chrome/font
policy, artifact paths, checks actually performed, corrected differences, and
remaining limitations. For a corpus, report each frame and requested criterion;
aggregate counts must retain failed, blocked, and untested entries.

Use explicit outcomes for each evidence type:

| Outcome | Meaning |
|---|---|
| Generated | Import/conversion and resource checks succeeded. |
| Static reviewed | The generated approximation was opened and reviewed. |
| Native pass | The identified build and required native criteria were tested and satisfied. |
| Fail | A required criterion has an observed mismatch. |
| Blocked / not run | A named prerequisite is missing or the check was not performed. |

Completion follows the requested evidence scope. Resources or a static preview
can complete a conversion-only request; native fidelity requires the native
checks above. Include any intentional design changes or font substitutions in
the result so they can be assessed separately from conversion correctness.

## Getting a plugin export

In a toolkit checkout, import `figma-plugin/manifest.json` as a Figma development
plugin. Select the desired frame, run **Figma to Android Exporter**, and save the
export JSON. The conversion skill itself consumes that file and requires no
Figma REST API credentials.

**Use images for text with missing fonts** is unchecked by default and is an
explicit opt-in for static artwork. With it off, missing-font status alone
leaves text native with the declared fallback. With it on, text that Figma marks
`node.hasMissingFont === true` can become an image preserving the current Figma
appearance, not a reconstruction of the missing font. Image text does not scale
with Android font settings. The export records
`_exportOptions.rasterizeMissingFonts` and the `missing-font` plan reason while
retaining source characters, runs, and a semantic label. A font map does not
override an authoritative opt-in raster plan; disable the option and re-export
when native text is wanted. Native conversion can proceed with fallback even
without matching font files. Check the visible result and retained semantics.
