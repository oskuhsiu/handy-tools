# Native AutoSize and readable layout

Read this when generating native text, especially when fallback fonts, longer
values or localized copy can change its footprint. Uniform AutoSize is mandatory
for every generated native TEXT node. It is the primary fit mechanism; relation
and layout repairs allocate pleasant finite space for it. Preserve editable full
strings, raw runs, relative/style spans, source geometry and source PNGs.

## Finite slots and policy

Each native text view needs finite measured width and height, derived by default
from source-local dimensions divided by conversion scale. AutoSize text does not
use `wrap_content` or horizontal scrolling to create an unbounded fitting axis.
Keep already finite flow FILL/weight allocations; other flow text uses finite
source or explicit override slots rather than intrinsic HUG text dimensions.
Parents may retain their source geometry or HUG behavior as appropriate.

The source font size in SP is the default AutoSize maximum. The initial minimum
is `min(12sp, maximum / 2)` and the step is 0.5sp. These are implementation
defaults, not business requirements or universal readability thresholds; an
explicit caller policy can set the range. Prefer the source maximum when it
fits. Do not hand-tune the current value to a fixed SP or disable AutoSize.
Legacy `textSizeSp` can only lower the maximum cap, never fix the runtime size.

An explicit `autoSize.maxLines` takes precedence, then source `maxLines`.
Otherwise `WIDTH_AND_HEIGHT` uses the explicit paragraph count, or one line
without newlines; other text wraps within the finite height.
Retain full strings/raw data. Explicit source `TRUNCATE` may preserve its
declared ellipsis and line cap; do not introduce new truncation, delete words
or force images to hide a layout defect. If the minimum cannot satisfy the
declared visible-content policy, or the fitted size is unreadable, expand/reflow
the available space rather than calling the result complete.

Slot alignment retains the source left/center/right and top/center/bottom
anchors. Width/height overrides can expand the available area without moving
those anchors; justify them from the actual parent or closed-shape space.
Representable rotated text uses a finite local slot around its source center;
unsupported affine geometry keeps its separate policy. A circle's bounding
rectangle is not its safe slot: inspect glyph ink against the actual inner
contour at the text's position.

Native uniform AutoSize requires Android API 26+. No AppCompat backport to older
devices is implied. Verify the target's actual support before claiming runtime
fit. AutoSize output uses fallback line spacing and avoids a fixed line height
that defeats fitting; record that design-line-height approximation separately.
Relative run spans remain relative to the selected base size.

## Inspect content and allocate space

Use actual screenshots at the declared/measured target system font scale and
record it with the build. Extra scales are acceptance requirements only when
requested; otherwise they are exploratory. Do not shrink target-scale text
solely to satisfy an invented enlarged-scale requirement.

Check representative dynamic values and requested locales, including long Latin
labels, German/Spanish expansion, CJK and RTL where relevant. Keep full strings
and correct ordering/shaping. A fit check using only English labels or short
digits does not establish internationalized behavior.
Include single glyphs and short units too: a view with AutoSize enabled can still
have glyph ink or line advance wider than its narrow slot.

Choose visual hierarchy, alignment, spacing and comfortable readable sizes,
not merely a collision-free smallest font. Establish relationships from source
parent/sibling geometry and approved design. Rows, gaps and eligible anchors can
allocate better finite slots. Chart ticks or nearby labels are not automatically
one row. Use explicit source identities rather than names or proximity rules.
Independent AutoSize can select different sizes and leave related text with
misaligned baselines even when both views fit. For a confirmed group aligned on
one line in the design, allocate width across the group and express its baseline
relationship; check the parent's visible bounds after native layout.
If fitting remains poor, revise space/reflow within scope and retest; serious
clipping, overlap or unreadable text remains an unresolved criterion.

## Express explicit decisions through the component map

Use the existing `--component-map` direct single-frame object, or the per-frame
envelope below. Every requested frame needs an entry; `{}` means no custom map
for that frame, while native AutoSize defaults still apply. Preserve other map
fields. These example measurements illustrate the shape, not a sizing rule:

```json
{
  "schemaVersion": 1,
  "frames": {
    "<changed frame ID>": {
      "layoutSafety": {
        "text": {
          "<text node ID>": {
            "autoSize": {
              "widthDp": 120,
              "heightDp": 40,
              "minTextSizeSp": 10,
              "maxTextSizeSp": 20,
              "stepGranularitySp": 0.5,
              "maxLines": 2
            },
            "verticalAnchor": "CENTER",
            "reason": "Measured parent space supports this finite slot and readable dynamic-text policy"
          }
        },
        "rows": [
          {
            "parentNodeId": "<source parent ID>",
            "childNodeIds": ["<first text child ID>", "<second text child ID>"],
            "gapDp": 4,
            "reason": "Approved design aligns these contiguous native siblings on one baseline"
          }
        ]
      }
    },
    "<unchanged frame ID>": {}
  }
}
```

Each text entry requires a reason and an explicit policy/override. `autoSize: {}`
is a valid request for defaults. Its optional fields are `widthDp`, `heightDp`,
`minTextSizeSp`, `maxTextSizeSp`, `stepGranularitySp` and `maxLines`; dimensions,
sizes and step must be finite/positive, with `0 < min < effective max` and a
positive integer line limit. Legacy `textSizeSp` remains a maximum-cap input.
`verticalAnchor` accepts `TOP`, `CENTER` or `BOTTOM` in eligible finite slots,
including source `textAutoResize: NONE`; it is no longer an auto-height-only
repair. Raw source text, run ratios and geometry remain unchanged.

Rows-only maps remain valid. Rows require a source FRAME/GROUP with
`layoutMode: NONE`, two or more ordered visible immediate native TEXT siblings
contiguous in source z-order, a nonnegative minimum gap and a reason. A child
belongs to at most one repair row. A nonroot full-parent row retains fixed
source width/HUG height; a subset or root-child row becomes a stable virtual
HUG/HUG row at the source union without replacing the viewport. Text inside
these rows still has finite AutoSize slots, not intrinsic HUG measurements.
Baseline-row/anchor conflicts, invalid identities, unsafe affine geometry and
raster/component-replacement conflicts must be handled through validation.

## Reconvert and independently verify

Keep earlier screenshots and failed fixed-size/non-AutoSize prototypes as
history, not acceptance evidence for this policy. Record the explicit map,
`layout_meta.json.component_map_provenance` hashes and
`layout_meta.json.layout_safety` requested/actual decisions, source geometry and
reasons. The repository's `validation/compare.py` and `validation/corpus.py` use
`--component-map` as a candidate-only frozen map; check installed help first.

Rebuild and independently inspect the actual target and content variants. The
native audit must record AutoSize runtime type, minimum/maximum/step, resolved
text size, finite measured slot, line limits/layout and full-text fit or faithful
source-declared truncation through API-appropriate getters or instrumentation. XML flags, conversion success and
Pillow previews alone do not prove AutoSize ran or that text is readable.

Review actual glyph ink, contour fit, visual hierarchy, localization, baseline
gaps and regressions at the primary scale and any explicitly required extra
scales. Save tested build identity, audit records and screenshots separately from
historical failures. AutoSize is mandatory, but a tiny fitted size is not a
beautiful/readable result. Missing native evidence limits acceptance; successful
layout safety still does not establish exact font/design fidelity.
