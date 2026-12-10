# Acquire fonts without blocking native conversion

Read this reference when source text has an unmapped family/style, an unusable
mapped file, or a font-fallback diagnostic. Work only with the supplied export,
caller-provided maps/files, and the caller's workspace. The plugin and converter
stay offline; acquisition is an agent step before or alongside conversion.

## Use supplied fonts and permitted substitutions

Inspect caller-provided files and their license/provenance first. Reuse usable
variants and existing substitution authorization for this conversion. Ask or
research only for variants that remain unresolved. Pass the verified map to the
first conversion and every rerun; inspect `font_manifest.json` and packaged font
hashes to confirm which files the app actually uses.

For a permitted substitute, keep the exported family/style as font-map keys
and inspect the actual file's family, width, weight and required glyphs. Retain
its applicable license and record `match_kind: substitute` in companion
evidence. Substitution permission belongs to the caller's conversion contract;
the skill does not select a default substitute family.

Validate source size, baseline, numeral/unit relationships and line breaks on
Android with the chosen files. If a source-aligned text group still drifts, use
the existing [layout-safety slots, anchors and baseline rows](layout-safety.md)
for explicit integration decisions and retest. A readable AutoSize fit alone
does not establish the reference's visual hierarchy. Record residual substitute
glyph differences separately from geometry or clipping defects.

## Identify and notify

Inspect visible source text and runs plus mapping/manifest diagnostics. Record
requested family, style, weight, italic state, and any required variable axes.
Distinguish a genuinely missing variant from an already usable supplied mapping.
Notify the user of the needed identities and ask once for files or preferred
alternatives; continue immediately without awaiting the answer. This question
is not a conversion gate.

## Establish a trusted source

Actively search the web for the requested family/style and its license. Accept
font assets only from one of these sources:

- The copyright owner, font author, or manufacturer's primary site.
- An official upstream repository whose identity is established by that primary
  site, rather than inferred from its repository name or hosting service.
- A reputable curated catalog/distribution with traceable upstream ownership and
  a license covering the same distributed version of the font.

Trace and record publisher/catalog → official repository or release → pinned
font asset and corresponding license. Search results, a repository hosted on a
popular service, or a page calling a font “free” do not establish this chain.
Other pages may locate an upstream source but are not download authority.
Establish the license identity, commercial-use permission, and relevant use and
redistribution limits from that evidence; “free” is not a licensing conclusion.
Preserve its text and required notices. For a derived static instance, verify
that modification is permitted and observe any naming conditions.

Bound the work to the identified upstream and a relevant trusted catalog, using
an alternate endpoint only when new evidence identifies it. After those avenues
fail, or when ownership/license identity cannot be verified, record
`UNVERIFIED` or unavailable with the checked sources/reason. Do not download or
use a font from an unverified mirror. Continue conversion with native fallback;
repeat searches only when a reply or new source changes the evidence.

## Apply the download gate

An official paid, commercial, or subscription font can be found even when the
caller has no applicable license. Record `FOUND_LICENSE_REQUIRED` with its
known official URL and needed rights, rather than “no source” or `UNVERIFIED`.
A commercial license offered for sale is not permission for this caller or copy.
Download only a legally accessible asset already covered by a verified applicable
license; no new purchase or subscription is inferred from the conversion task.
If the required rights are absent, notify the user and continue native fallback.

A trusted source plus verified applicable rights for this copy and target use
allows the actual commercial-use font download within the conversion task. If a free font is personal-use
or noncommercial-only, read its license/source pages but download no font bytes
before explicit user confirmation of that specific font and restriction. Show
the restriction and source URL and ask a nonblocking confirmation question.
Unanswered or unconfirmed means continue conversion immediately with native
fallback; elapsed time, absence, or a general request to finish is not consent.
Reuse an earlier explicit confirmation for the same font/restriction/scope.

Later explicit confirmation permits the restricted download with the license and
confirmation provenance retained. It does not grant commercial-use rights:
map/use the file only where its license permits the target use, and retain
fallback when the target requires rights not granted. An unknown license or
unverified source remains `UNVERIFIED`: no download or automatic use. Substitute
families follow this same gate in addition to the user's alternatives policy.

## Download bytes and verify identity

When a matching asset from the verified source passes the download gate,
actually download its TTF/OTF bytes and license into a task-specific font folder
in the caller's workspace. Follow trusted release/download links, use bounded
network timeouts, and prefer an immutable revision or versioned release. Record
the final resolved URL/ref, not only a landing-page link. A URL list, a browser
preview, an HTML error page, or a renamed WOFF file is not a downloaded usable
TTF/OTF. Retain successful files and their license; keep incomplete downloads out
of the font map. No operating-system font installation or global configuration
changes are needed.

Inspect the downloaded bytes with available font-inspection tooling, such as
fontTools in the task's Python environment. Verify that the font opens and record
its actual preferred family/subfamily (name IDs 16/17, or 1/2 when absent),
weight (`OS/2.usWeightClass`), italic/style metadata, and variable axes when
present. Check these against the requested identity; filenames and catalog
labels alone are insufficient. Verify required glyph coverage when relevant.
Hash the actual file with SHA-256 and preserve the inspection result.

Prefer an official static variant for the requested weight/style. For a
variable-only release, inspect its axes/ranges and the converter/Android target's
actual selection behavior. Use it only when the requested axes are demonstrably
selected, or create a license-compatible static instance and verify that output's
identity, weight/style, axes, and bytes before mapping. Record the input ref,
instancing settings/tool, and resulting hash. If the available pipeline cannot
establish the requested instance, report it unavailable for that style and use
native fallback; never map a default weight as a different requested weight.

For an exact match, verify family/style/weight together. A different family is a
substitute even if visually similar. Apply substitutes only when alternatives
are already allowed by the user; otherwise mention the candidate in the
nonblocking notice and retain the declared platform fallback. For permitted
substitutes, record requested source identity → actual downloaded identity and
`match_kind: substitute`; do not describe them as the original font.

## Map, convert, and deliver evidence

Keep acquisition provenance separate from the strict converter font-map format:

```json
{
  "fonts": [
    {
      "family": "<source family>",
      "style": "<source style>",
      "path": "fonts/verified-style.ttf",
      "resource": "verified_style"
    }
  ]
}
```

Map keys use the exported source family/style; paths are relative to the map
file and `resource` is optional. Put only verified usable files in this map.
Store companion evidence alongside the font files: requested identity, actual
preferred family/style/weight/axes, exact/substitute classification and existing
substitution authorization, trusted source chain, final URLs/ref, license path
and identity/commercial-use limits, any restricted-download confirmation and its
exact scope, file path/SHA-256, inspection method/results, and any failure or
remaining uncertainty. These provenance fields do not belong in the converter's
strict `fonts` entries. Preserve required licenses with delivered font assets.

Run conversion with the resulting `--font-map`, or omit unavailable mappings and
finish with declared native fallback. Check that used copied font hashes in
`font_manifest.json` agree with the verified downloads. Report acquired files,
licenses, source-to-actual mappings, unavailable variants and residual typography
issues. Download/acquisition success and native editable text do not establish
exact Android typography or design PASS; perform the requested native checks
and keep their actual outcomes separate.
