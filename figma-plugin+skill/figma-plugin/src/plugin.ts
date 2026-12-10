// Figma to Android Exporter — Plugin Sandbox Code
// Extracts frame data in Figma REST API compatible format + base64 images.

// --- Constants (mirrored from figma_utils.py) ---

const SHAPE_TYPES = new Set([
  'VECTOR', 'BOOLEAN_OPERATION', 'STAR', 'LINE',
  'REGULAR_POLYGON', 'ELLIPSE',
]);

const CONTAINER_TYPES = new Set([
  'FRAME', 'COMPONENT', 'INSTANCE', 'COMPONENT_SET', 'GROUP', 'SECTION',
]);

const MAX_DRAWABLE_NAME_LEN = 40;
const IMAGE_EXPORT_CONCURRENCY = 5;
const EXPORTER_VERSION = '1.1.0';
const CAPABILITIES = ['local-geometry', 'text-runs-utf16', 'auto-layout', 'asset-manifest', 'export-plan', 'frame-batch', 'component-metadata', 'native-text-style-approximation'];

// --- Utility functions ---

function sanitizeId(name: string): string {
  if (!name) return '';
  let s = name.toLowerCase();
  s = s.replace(/[^a-z0-9_]+/g, '_');
  s = s.replace(/^_+|_+$/g, '');
  s = s.replace(/_+/g, '_');
  if (s && /^\d/.test(s)) s = '_' + s;
  return s;
}

function cleanNodeId(nodeId: string): string {
  return nodeId.replace(/[:;]/g, '_');
}

function nodeToDrawableName(node: { id: string; name?: string }): string {
  const name = sanitizeId(node.name || '');
  const nid = cleanNodeId(node.id);
  if (name && name.length <= MAX_DRAWABLE_NAME_LEN) {
    return `${name}_${nid}`;
  }
  return `img_${nid}`;
}

// --- Font weight parsing ---

const FONT_WEIGHT_ENTRIES: [string, number][] = [
  ['thin', 100], ['hairline', 100],
  ['extralight', 200], ['ultralight', 200],
  ['light', 300],
  ['regular', 400], ['normal', 400],
  ['medium', 500],
  ['semibold', 600], ['demibold', 600],
  ['bold', 700],
  ['extrabold', 800], ['ultrabold', 800],
  ['black', 900], ['heavy', 900],
];

function parseFontWeight(fontName: FontName): number {
  const style = fontName.style.toLowerCase().replace(/[^a-z]/g, '');
  for (const [key, weight] of [...FONT_WEIGHT_ENTRIES].sort((a, b) => b[0].length - a[0].length)) {
    if (style.includes(key)) return weight;
  }
  return 400;
}

const TEXT_SEGMENT_FIELDS = [
  'fontName', 'fontSize', 'fontWeight', 'fontStyle', 'letterSpacing', 'lineHeight', 'fills',
  'textDecoration', 'textDecorationStyle', 'textDecorationOffset', 'textDecorationThickness',
  'textDecorationColor', 'textDecorationSkipInk', 'textStyleOverrides',
  'textCase', 'textStyleId', 'fillStyleId', 'paragraphIndent',
  'paragraphSpacing', 'listOptions', 'listSpacing', 'indentation', 'hyperlink',
  'openTypeFeatures', 'boundVariables',
] as const;

function getTextSegments(node: TextNode) {
  return node.characters.length
    ? node.getStyledTextSegments([...TEXT_SEGMENT_FIELDS], 0, node.characters.length)
    : [];
}

function getTextProperties(node: TextNode, first?: Partial<StyledTextSegment>) {
  const fontName = first?.fontName ?? (node.fontName === figma.mixed ? undefined : node.fontName);
  return {
    fontName: {
      family: typeof fontName?.family === 'string' ? fontName.family : 'Inter',
      style: typeof fontName?.style === 'string' ? fontName.style : 'Regular',
    },
    fontSize: first?.fontSize ?? (node.fontSize === figma.mixed ? 14 : node.fontSize),
    letterSpacing: first?.letterSpacing ?? (node.letterSpacing === figma.mixed ? { unit: 'PIXELS', value: 0 } : node.letterSpacing),
    lineHeight: first?.lineHeight ?? (node.lineHeight === figma.mixed ? { unit: 'AUTO' } : node.lineHeight),
    fills: first?.fills ?? (node.fills === figma.mixed ? [] : node.fills),
  };
}

function textStyle(node: TextNode, properties: ReturnType<typeof getTextProperties>, raw?: Partial<StyledTextSegment>) {
  const {fontName, fontSize, letterSpacing, lineHeight} = properties;
  const {characters: _characters, start: _start, end: _end, fills: _fills, ...rawStyle} = raw || {} as any;
  return {
    ...rawStyle,
    fontFamily: fontName.family,
    fontStyle: fontName.style,
    fontPostScriptName: `${fontName.family}-${fontName.style.replace(/\s+/g, '')}`,
    fontWeight: raw?.fontWeight ?? parseFontWeight(fontName),
    fontSize,
    textAlignHorizontal: node.textAlignHorizontal,
    textAlignVertical: node.textAlignVertical,
    letterSpacing: letterSpacing.unit === 'PERCENT' ? letterSpacing.value / 100 * fontSize : letterSpacing.value,
    letterSpacingRaw: letterSpacing,
    lineHeightRaw: lineHeight,
    lineHeightPx: lineHeight.unit === 'AUTO' ? fontSize * 1.2
      : lineHeight.unit === 'PERCENT' ? fontSize * lineHeight.value / 100 : lineHeight.value,
    lineHeightUnit: lineHeight.unit === 'AUTO' ? 'INTRINSIC_%'
      : lineHeight.unit === 'PERCENT' ? 'FONT_SIZE_%' : 'PIXELS',
  };
}

// Native resources support shared typography with bold/italic/color spans.
// Every other rendering decision is explicit in the plan, never a first-run flatten.
function unsupportedTextRuns(runs: {style: Record<string, any>; fills: readonly any[]}[]): string | undefined {
  if (!runs.length) return undefined;
  const first = runs[0].style;
  for (const run of runs) {
    const style = run.style;
    if (style.fontFamily !== first.fontFamily) return 'unsupported-text-runs: mixed-font-family';
    if (style.fontSize !== first.fontSize) return 'unsupported-text-runs: mixed-font-size';
    for (const key of ['letterSpacingRaw', 'lineHeightRaw']) {
      if (JSON.stringify(style[key]) !== JSON.stringify(first[key])) {
        return `unsupported-text-runs: mixed-${key === 'letterSpacingRaw' ? 'letter-spacing' : 'line-height'}`;
      }
    }
    if (style.fontWeight !== first.fontWeight && ![400, 700].includes(style.fontWeight)) {
      return 'unsupported-text-runs: mixed-font-weight';
    }
    if (style.textDecoration && style.textDecoration !== 'NONE') return 'unsupported-text-style: text-decoration';
    if (style.textCase && style.textCase !== 'ORIGINAL') return 'unsupported-text-style: text-case';
    if (style.listOptions && style.listOptions.type !== 'NONE') return 'unsupported-text-style: list';
    if (['paragraphIndent', 'paragraphSpacing', 'indentation', 'listSpacing'].some(key => style[key])) {
      return 'unsupported-text-style: paragraph-spacing-or-indent';
    }
    if (style.openTypeFeatures && Object.keys(style.openTypeFeatures).length) return 'unsupported-text-style: open-type-features';
    const fills = run.fills.filter(fill => fill.visible !== false);
    if (fills.length !== 1 || fills[0].type !== 'SOLID' || (fills[0].opacity ?? 1) !== 1) {
      return 'unsupported-text-style: fill';
    }
  }
  if (runs.some(run => run.style.fontWeight !== first.fontWeight)
    && ![400, 700].includes(first.fontWeight)) return 'unsupported-text-runs: mixed-font-weight';
  return undefined;
}

interface ExportDiagnostics {
  stage: string;
  scale?: number;
  frame?: string;
  node?: string;
}

function describeNode(node: SceneNode): string {
  return `${node.type} ${JSON.stringify(node.name)} (${node.id})`;
}

function formatExportError(error: unknown, diagnostics: ExportDiagnostics): string {
  const stack = error && typeof error === 'object' && 'stack' in error && typeof error.stack === 'string'
    ? error.stack : 'Stack unavailable in this Figma runtime.';
  return [
    'Figma to Android Exporter',
    `Time: ${new Date().toISOString()}`,
    `Stage: ${diagnostics.stage}`,
    `Scale: ${diagnostics.scale ?? 'not selected'}`,
    `Frame: ${diagnostics.frame ?? 'not selected'}`,
    `Node: ${diagnostics.node ?? 'not applicable'}`,
    `Error: ${String(error)}`,
    '', 'Stack:', stack,
  ].join('\n');
}

// --- Node classification (mirrors figma_utils.py) ---

type Classification = 'text' | 'image' | 'image_group' | 'background' | 'container' | 'skip';

function getVisibleFills(node: SceneNode): readonly Paint[] {
  if (!('fills' in node) || node.fills === figma.mixed) return [];
  return (node.fills as readonly Paint[]).filter(f => f.visible !== false);
}

function getVisibleStrokes(node: SceneNode): readonly Paint[] {
  if (!('strokes' in node)) return [];
  const strokes = node.strokes;
  return (strokes as readonly Paint[]).filter((s: Paint) => s.visible !== false);
}

// Single-pass subtree scan: returns both flags in one recursion.
function scanSubtree(node: SceneNode): { hasText: boolean; hasVisual: boolean } {
  if (!node.visible) return { hasText: false, hasVisual: false };
  let hasVisual = getVisibleFills(node).length > 0 || getVisibleStrokes(node).length > 0;
  let hasText = node.type === 'TEXT';
  if ('children' in node) {
    for (const child of (node as FrameNode).children) {
      if (hasText && hasVisual) break;
      const r = scanSubtree(child);
      hasText = hasText || r.hasText;
      hasVisual = hasVisual || r.hasVisual;
    }
  }
  return { hasText, hasVisual };
}

function classifyNode(node: SceneNode): Classification {
  if (!node.visible) return 'skip';

  const fills = getVisibleFills(node);
  const hasImageFill = fills.some(f => f.type === 'IMAGE');

  if (node.type === 'TEXT') return 'text';
  if (hasImageFill) return 'image';
  if (SHAPE_TYPES.has(node.type)) return 'image';

  if (CONTAINER_TYPES.has(node.type)) {
    const container = node as FrameNode | GroupNode;
    const visibleChildren = container.children.some(c => c.visible);

    if (!visibleChildren) {
      return fills.length > 0 || getVisibleStrokes(node).length > 0 ? 'background' : 'skip';
    }

    const scan = scanSubtree(node);
    if (!scan.hasText && scan.hasVisual) return 'image_group';
    return 'container';
  }

  if (node.type === 'RECTANGLE') {
    const strokes = getVisibleStrokes(node);
    return (fills.length > 0 || strokes.length > 0) ? 'background' : 'skip';
  }

  return 'skip';
}

// Version 1 keeps authored H/V flow structure available to the consumer's flow planner.
// The legacy classifier remains unchanged for unversioned exports and parity checks.
function classifyNodeForExport(node: SceneNode, containsFlow: boolean): Classification {
  if (node.visible && containsFlow && CONTAINER_TYPES.has(node.type)) return 'container';
  return classifyNode(node);
}

function flowContainerIds(root: {id: string; visible?: boolean; layoutMode?: string; children?: readonly any[]}): Set<string> {
  const ids = new Set<string>();
  function visit(node: {id: string; visible?: boolean; layoutMode?: string; children?: readonly any[]}): boolean {
    if (node.visible === false) return false;
    const childFlow = (node.children || []).map(visit).some(Boolean);
    // Serialized nodes already guarded metadata getters. Preflight may inspect host nodes.
    let ownFlow = false;
    try { ownFlow = node.layoutMode === 'HORIZONTAL' || node.layoutMode === 'VERTICAL'; } catch { /* Export records the failed metadata getter. */ }
    if (ownFlow || childFlow) ids.add(node.id);
    return ownFlow || childFlow;
  }
  visit(root);
  return ids;
}

function unsupportedFlowContainerStyle(node: SceneNode, serialized: SerializedNode, root: SceneNode): string | undefined {
  const affine = unsupportedTextTransform(node, root);
  if (affine) return affine;
  if (getVisibleFills(node).some(fill => fill.type === 'IMAGE')) return 'unsupported-flow-container-style: image-fill';
  if (serialized.isMask) return 'unsupported-flow-container-style: mask';
  if (serialized.blendMode && !['NORMAL', 'PASS_THROUGH'].includes(serialized.blendMode)) {
    return 'unsupported-flow-container-style: blend-mode';
  }
  return undefined;
}

// --- Shallow clone helpers (avoid JSON.parse/stringify on hot path) ---

function shallowClonePaint(paint: Paint): object {
  const clone: any = { ...paint };
  // Convert Plugin API gradientTransform to REST API gradientHandlePositions
  if (clone.gradientTransform && !clone.gradientHandlePositions) {
    // Plugin matrices map object coordinates INTO gradient space. REST handles
    // live in object space, so apply the inverse to the canonical handles.
    const [[a, b, tx], [c, d, ty]] = clone.gradientTransform;
    const determinant = a * d - b * c;
    if (!Number.isFinite(determinant) || determinant === 0) {
      throw new Error('Cannot export a gradient with a singular transform.');
    }
    const startX = clone.type === 'GRADIENT_LINEAR' ? 0 : 0.5;
    clone.gradientHandlePositions = [[startX, 0.5], [1, 0.5], [startX, 1]].map(([x, y]) => ({
      x: (d * (x - tx) - b * (y - ty)) / determinant,
      y: (-c * (x - tx) + a * (y - ty)) / determinant,
    }));
    // Retain the original transform alongside REST-compatible handles.
  }
  // Clone nested color/stops objects (shallow is sufficient for these flat structures)
  if (clone.color) clone.color = { ...clone.color };
  if (clone.gradientStops) {
    clone.gradientStops = clone.gradientStops.map((s: any) => ({
      ...s, color: { ...s.color },
    }));
  }
  return clone;
}

function serializeFills(fills: readonly Paint[]): object[] {
  return fills.map(shallowClonePaint);
}

function serializeEffects(effects: readonly Effect[]): object[] {
  return effects.map(e => {
    const clone: any = { ...e };
    if (clone.color) clone.color = { ...clone.color };
    if (clone.offset) clone.offset = { ...clone.offset };
    return clone;
  });
}

// --- Serialize node tree to REST API compatible format ---

interface SerializedNode {
  id: string;
  name: string;
  type: string;
  visible: boolean;
  absoluteBoundingBox: Rect;
  localSize: {width: number; height: number};
  absoluteTransform: Transform;
  absoluteRenderBounds?: Rect | null;
  children?: SerializedNode[];
  [key: string]: any;
}

interface ExportEntry {
  node: SceneNode;
  drawableName: string;
}

interface WalkResult {
  document: SerializedNode;
  nodeCount: number;
  exportEntries: ExportEntry[];
}

function computeBoundingBox(node: SceneNode): { x: number; y: number; width: number; height: number } {
  const transform = node.absoluteTransform;
  const tx = transform[0][2];
  const ty = transform[1][2];

  // Only translation may use the fast path: inspect BOTH axes exactly.
  const isIdentity = transform[0][0] === 1 && transform[0][1] === 0
    && transform[1][0] === 0 && transform[1][1] === 1;

  if (!isIdentity) {
    const w = node.width;
    const h = node.height;
    const corners = [
      { x: 0, y: 0 },
      { x: w, y: 0 },
      { x: w, y: h },
      { x: 0, y: h },
    ];
    let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
    for (const c of corners) {
      const px = transform[0][0] * c.x + transform[0][1] * c.y + tx;
      const py = transform[1][0] * c.x + transform[1][1] * c.y + ty;
      minX = Math.min(minX, px);
      minY = Math.min(minY, py);
      maxX = Math.max(maxX, px);
      maxY = Math.max(maxY, py);
    }
    return { x: minX, y: minY, width: maxX - minX, height: maxY - minY };
  }

  return { x: tx, y: ty, width: node.width, height: node.height };
}

function copyOptionalMetadata(node: SceneNode, result: SerializedNode, key: string, target = key) {
  try {
    if (!(key in node)) return;
    const value = (node as any)[key];
    if (value === figma.mixed || value === undefined) return;
    if (target === 'componentKey' && typeof value !== 'string') return;
    result[target] = value;
  } catch (error) {
    // Component-set errors can make otherwise valid instance metadata getters throw.
    // Preserve geometry and assets, and keep the exact failed property on the node.
    const warning = `Metadata unavailable for ${result.type} ${JSON.stringify(result.name)} (${result.id}), property ${key}: ${String(error)}`;
    (result.exportMetadataWarnings ||= []).push(warning);
  }
}

// Single-pass: serialize node tree, count nodes, and collect image export entries
function serializeAndCollect(
  node: SceneNode,
  depth: number,
  exportEntries: ExportEntry[],
  diagnostics?: ExportDiagnostics,
): { serialized: SerializedNode; count: number } {
  if (diagnostics) diagnostics.node = describeNode(node);
  const result: SerializedNode = {
    id: node.id,
    name: node.name,
    type: node.type,
    visible: node.visible,
    absoluteBoundingBox: computeBoundingBox(node),
    localSize: {width: node.width, height: node.height},
    absoluteTransform: node.absoluteTransform.map(row => [...row]) as Transform,
  };

  // Rendered bounds (stroke/effect-aware) — matches exportAsync output size.
  // Consumers rendering exported PNGs should prefer this over absoluteBoundingBox.
  if ('absoluteRenderBounds' in node) {
    const rb = (node as SceneNode & { absoluteRenderBounds: Rect | null }).absoluteRenderBounds;
    result.absoluteRenderBounds = rb
      ? { x: rb.x, y: rb.y, width: rb.width, height: rb.height }
      : null;
  }

  let count = 1;
  const segments = node.type === 'TEXT' ? getTextSegments(node) : [];
  const textProperties = node.type === 'TEXT' ? getTextProperties(node, segments[0]) : undefined;
  // Preserve synchronous metadata; resolve instance component identity separately.
  for (const key of ['layoutSizingHorizontal', 'layoutSizingVertical', 'primaryAxisSizingMode',
    'counterAxisSizingMode', 'primaryAxisAlignItems', 'counterAxisAlignItems', 'counterAxisAlignContent',
    'paddingTop', 'paddingRight', 'paddingBottom', 'paddingLeft', 'itemSpacing', 'counterAxisSpacing',
    'layoutGrow', 'layoutAlign', 'layoutPositioning', 'layoutWrap', 'boundVariables',
    'minWidth', 'maxWidth', 'minHeight', 'maxHeight',
    'componentId', 'componentKey', 'componentProperties', 'componentPropertyDefinitions', 'componentPropertyReferences', 'variantProperties',
    'isMask', 'maskType']) {
    copyOptionalMetadata(node, result, key);
  }

  if (node.type === 'COMPONENT' || node.type === 'COMPONENT_SET') {
    copyOptionalMetadata(node, result, 'key', 'componentKey');
  }

  // Opacity
  if ('opacity' in node) {
    result.opacity = (node as FrameNode).opacity;
  }

  // BlendMode
  if ('blendMode' in node) {
    result.blendMode = (node as FrameNode).blendMode;
  }

  // Fills
  if ('fills' in node) {
    const fills = node.fills;
    if (fills !== figma.mixed) {
      result.fills = serializeFills(fills as readonly Paint[]);
    } else if (node.type === 'TEXT') {
      result.fills = serializeFills(textProperties!.fills);
    } else {
      result.fills = [];
    }
  }

  // Strokes are a readonly Paint[] in the Plugin API, including TextNode.
  if ('strokes' in node) {
    const strokes = node.strokes;
    result.strokes = strokes.map(shallowClonePaint);
  }

  // StrokeWeight
  if ('strokeWeight' in node) {
    const sw = node.strokeWeight;
    result.strokeWeight = (sw === figma.mixed) ? 0 : sw as number;
  }

  // StrokeAlign
  if ('strokeAlign' in node) {
    result.strokeAlign = (node as GeometryMixin & SceneNode).strokeAlign;
  }

  // CornerRadius
  if ('cornerRadius' in node) {
    const cr = (node as RectangleNode).cornerRadius;
    if (cr === figma.mixed) {
      const rn = node as RectangleNode;
      result.cornerRadius = 0;
      result.rectangleCornerRadii = [
        rn.topLeftRadius,
        rn.topRightRadius,
        rn.bottomRightRadius,
        rn.bottomLeftRadius,
      ];
    } else {
      result.cornerRadius = cr;
    }
  }

  // Effects
  if ('effects' in node) {
    result.effects = serializeEffects((node as FrameNode).effects);
  }

  // ClipsContent
  if ('clipsContent' in node) {
    result.clipsContent = (node as FrameNode).clipsContent;
  }

  // LayoutMode
  if ('layoutMode' in node) {
    result.layoutMode = (node as FrameNode).layoutMode;
  }

  // TEXT node properties
  if (node.type === 'TEXT') {
    const textNode = node as TextNode;
    result.characters = textNode.characters;

    result.textAutoResize = textNode.textAutoResize;
    result.hasMissingFont = textNode.hasMissingFont;
    result.style = textStyle(textNode, textProperties!, segments[0]);
    result.textRuns = segments.map(segment => ({
      start: segment.start,
      end: segment.end,
      characters: segment.characters,
      style: textStyle(textNode, getTextProperties(textNode, segment), segment),
      fills: serializeFills(segment.fills),
    }));
  }

  // Children + classification-based export collection (single pass)
  if ('children' in node) {
    const container = node as FrameNode | GroupNode;
    result.children = [];
    for (const child of container.children) {
      if (!child.visible) continue;
      if (diagnostics) diagnostics.node = describeNode(child);

      // Every child is eligible; only the selected root itself is excluded.
      const cls = classifyNode(child);
      if (cls === 'image' || cls === 'image_group') {
        exportEntries.push({ node: child, drawableName: nodeToDrawableName(child) });
        // Still serialize but don't recurse children for export collection
        const childResult = serializeAndCollect(child, depth + 1, [], diagnostics);
        result.children.push(childResult.serialized);
        count += childResult.count;
        continue;
      }

      const childResult = serializeAndCollect(child, depth + 1, exportEntries, diagnostics);
      result.children.push(childResult.serialized);
      count += childResult.count;
    }
  }

  return { serialized: result, count };
}

interface ComponentMetadata {
  componentId?: string;
  componentKey?: string;
  warning?: string;
}

interface ComponentResolutionCache {
  instances: Map<string, Promise<ComponentMetadata>>;
  components: Map<string, ComponentMetadata>;
}

function componentResolutionCache(): ComponentResolutionCache {
  return {instances: new Map(), components: new Map()};
}

async function hydrateComponentMetadata(
  root: SceneNode, serializedNodes: Map<string, SerializedNode>,
  cache: ComponentResolutionCache, warnings: string[],
) {
  const instances: InstanceNode[] = [];
  function visit(node: SceneNode) {
    if (!node.visible) return;
    if (node.type === 'INSTANCE') instances.push(node);
    if ('children' in node) node.children.forEach(visit);
  }
  visit(root);
  async function resolve(node: InstanceNode): Promise<ComponentMetadata> {
    const serialized = serializedNodes.get(node.id)!;
    if (serialized.componentId && serialized.componentKey) {
      return {componentId: serialized.componentId, componentKey: serialized.componentKey};
    }
    if (serialized.componentId && cache.components.has(serialized.componentId)) {
      return cache.components.get(serialized.componentId)!;
    }
    try {
      // mainComponent is write-only under dynamic-page access. Never read it.
      const component = await node.getMainComponentAsync();
      if (!component) return {warning: 'Main component is unavailable or detached.'};
      const cached = cache.components.get(component.id);
      if (cached) return cached;
      const metadata: ComponentMetadata = {componentId: component.id};
      try {
        const key = component.key;
        if (key) metadata.componentKey = key;
        else metadata.warning = 'Main component has no available component key.';
      } catch (error) {
        metadata.warning = `Main component key is unavailable: ${String(error)}`;
      }
      cache.components.set(component.id, metadata);
      return metadata;
    } catch (error) {
      return {warning: String(error)};
    }
  }
  for (let index = 0; index < instances.length; index += IMAGE_EXPORT_CONCURRENCY) {
    await Promise.all(instances.slice(index, index + IMAGE_EXPORT_CONCURRENCY).map(async node => {
      if (!cache.instances.has(node.id)) cache.instances.set(node.id, resolve(node));
      const metadata = await cache.instances.get(node.id)!;
      const serialized = serializedNodes.get(node.id)!;
      if (metadata.componentId) serialized.componentId = metadata.componentId;
      if (metadata.componentKey) serialized.componentKey = metadata.componentKey;
      if (metadata.warning) {
        const message = `Component metadata unavailable for ${describeNode(node)}: ${metadata.warning} Explicit nodeId/name mappings remain available.`;
        serialized.componentMetadataWarning = metadata.warning;
        warnings.push(message);
      }
    }));
  }
}

interface ExportOptions {
  rasterizeMissingFonts: boolean;
}

// --- Main export logic ---

async function exportFrame(frameNode: SceneNode, exportScale: number = 2, diagnostics: ExportDiagnostics = { stage: 'serializing nodes' }, componentCache = componentResolutionCache(), exportOptions: ExportOptions = {rasterizeMissingFonts: false}) {
  diagnostics.stage = 'serializing nodes';
  figma.ui.postMessage({ type: 'progress', message: 'Serializing nodes...' });

  // Single-pass: serialize + count + collect export entries
  const exportEntries: ExportEntry[] = [];
  const { serialized: document, count: nodeCount } = serializeAndCollect(frameNode, 0, exportEntries, diagnostics);
  diagnostics.node = undefined;
  const warnings: string[] = [];

  // The explicit plan owns new classification decisions; legacy helpers remain stable.
  const exportPlan: Record<string, any> = {};
  exportEntries.length = 0;
  const serializedNodes = new Map<string, SerializedNode>();
  function indexSerialized(node: SerializedNode) {
    serializedNodes.set(node.id, node);
    if (node.exportMetadataWarnings) warnings.push(...node.exportMetadataWarnings);
    node.children?.forEach(indexSerialized);
  }
  indexSerialized(document);
  const flowIds = flowContainerIds(document);
  function collect(node: SceneNode, covered = false) {
    if (!node.visible) return;
    const serialized = serializedNodes.get(node.id)!;
    const classification = node === frameNode ? 'container' : classifyNodeForExport(node, flowIds.has(node.id));
    const explicitMissingFont = node.type === 'TEXT' && exportOptions.rasterizeMissingFonts
      && serialized.hasMissingFont === true && node.characters.length > 0;
    const affine = node.type === 'TEXT' ? unsupportedTextTransform(node, frameNode) : undefined;
    const styleApproximation = node.type === 'TEXT' ? unsupportedTextRuns(serialized.textRuns) : undefined;
    const containerFallback = node.type !== 'TEXT' && node !== frameNode && flowIds.has(node.id)
      ? unsupportedFlowContainerStyle(node, serialized, frameNode) : undefined;
    const reason = explicitMissingFont ? 'missing-font' : affine || styleApproximation || containerFallback;
    const raster = !covered && (classification === 'image' || classification === 'image_group'
      || explicitMissingFont || !!affine || !!containerFallback);
    const reasonCode = explicitMissingFont ? 'missing-font' : affine ? 'unsupported-affine'
      : styleApproximation ? 'text-style-approximation'
      : containerFallback?.startsWith('unsupported-relative-affine:') ? 'unsupported-affine'
      : containerFallback ? 'unsupported-container-style' : undefined;
    const decisionSource = explicitMissingFont ? 'explicit-static-option'
      : affine || containerFallback?.startsWith('unsupported-relative-affine:') ? 'automatic-geometry-fallback'
      : styleApproximation ? 'automatic-style-approximation'
      : containerFallback ? 'automatic-container-fallback' : undefined;
    exportPlan[node.id] = {
      classification,
      renderMode: covered || classification === 'skip' ? 'skip' : raster ? 'raster' : 'native',
      ...(covered ? {reason: 'covered-by-raster-ancestor'} : {}),
      ...(raster ? {assetRef: node.id} : {}),
      ...(!covered && reason ? {reason, reasonCode, decisionSource, ...(node.type === 'TEXT' ? {semanticLabel: node.characters} : {})} : {}),
    };
    if (!covered && !raster && styleApproximation) {
      warnings.push(`Native text style approximation for ${describeNode(node)}: ${styleApproximation}. Text remains editable; inspect the source runs and converter diagnostics.`);
    }
    if (raster) exportEntries.push({node, drawableName: stableDrawableName(node.id)});
    if ('children' in node) for (const child of node.children) collect(child, covered || raster);
  }
  collect(frameNode);
  diagnostics.stage = 'resolving component metadata';
  await hydrateComponentMetadata(frameNode, serializedNodes, componentCache, warnings);
  diagnostics.stage = 'exporting images';
  const exportedImages: Record<string, string> = {};
  const assetManifest: Record<string, any> = {};

  figma.ui.postMessage({
    type: 'progress',
    message: `Exporting ${exportEntries.length} images at ${exportScale}x (${nodeCount} nodes)...`,
  });

  for (let i = 0; i < exportEntries.length; i += IMAGE_EXPORT_CONCURRENCY) {
    const batch = exportEntries.slice(i, i + IMAGE_EXPORT_CONCURRENCY);
    const failures: string[] = [];
    await Promise.all(batch.map(async entry => {
      // async callback also catches synchronous exportAsync/getter failures.
      try {
        const id = entry.node.id;
        const bytes = await entry.node.exportAsync({
          format: 'PNG',
          constraint: { type: 'SCALE', value: exportScale },
        });
        const dimensions = pngDimensions(bytes);
        assetManifest[id] = {
          drawableName: stableDrawableName(id), ...dimensions, exportScale,
          logicalBounds: computeBoundingBox(entry.node),
          renderBounds: ('absoluteRenderBounds' in entry.node && entry.node.absoluteRenderBounds) || computeBoundingBox(entry.node),
        };
        exportedImages[id] = figma.base64Encode(bytes);
      } catch (err) {
        failures.push(`${entry.drawableName}: ${String(err)}`);
      }
    }));
    if (failures.length) {
      throw new Error(`Required PNG export failed (${failures.length}): ${failures.join('; ')}. Please retry.`);
    }

    const done = Math.min(i + IMAGE_EXPORT_CONCURRENCY, exportEntries.length);
    figma.ui.postMessage({
      type: 'progress',
      message: `Exported ${done}/${exportEntries.length} images...`,
    });
  }

  // Export full-frame screenshot at scale=1 for visual comparison
  diagnostics.stage = 'exporting frame screenshot';
  figma.ui.postMessage({ type: 'progress', message: 'Exporting frame screenshot...' });
  let frameScreenshot: string | null = null;
  try {
    const frameBytes = await frameNode.exportAsync({
      format: 'PNG',
      constraint: { type: 'SCALE', value: 1 },
    });
    frameScreenshot = figma.base64Encode(frameBytes);
  } catch (err) {
    warnings.push(`Frame screenshot unavailable: ${String(err)}`);
  }

  // Assemble output
  diagnostics.stage = 'assembling JSON';
  const output: Record<string, any> = {
    schemaVersion: 1,
    exporterVersion: EXPORTER_VERSION,
    capabilities: CAPABILITIES,
    name: figma.root.name,
    nodes: {
      [frameNode.id]: {
        document,
      },
    },
    _exportOptions: {...exportOptions},
    _exportedImages: exportedImages,
    _assetManifest: assetManifest,
    _exportPlan: exportPlan,
  };
  if (frameScreenshot) {
    output._frameScreenshot = frameScreenshot;
  }
  if (warnings.length) output._exportWarnings = warnings;

  return output;
}

function stableDrawableName(id: string): string {
  return `img_${cleanNodeId(id).toLowerCase().replace(/[^a-z0-9_]/g, '_')}`;
}

function pngDimensions(bytes: Uint8Array): {width: number; height: number} {
  const signature = [137, 80, 78, 71, 13, 10, 26, 10];
  if (bytes.length < 24 || signature.some((v, i) => bytes[i] !== v)
    || String.fromCharCode(...bytes.slice(12, 16)) !== 'IHDR') {
    throw new Error('PNG export returned an invalid PNG header.');
  }
  const read = (i: number) => bytes[i] * 16777216 + bytes[i + 1] * 65536 + bytes[i + 2] * 256 + bytes[i + 3];
  const width = read(16), height = read(20);
  if (!width || !height) throw new Error('PNG export has empty dimensions.');
  return {width, height};
}

function unsupportedTextTransform(node: SceneNode, root: SceneNode): string | undefined {
  const [[ra, rb], [rc, rd]] = root.absoluteTransform;
  const determinant = ra * rd - rb * rc;
  if (Math.abs(determinant) < 1e-10) return 'unsupported-relative-affine: singular-root';
  const [[na, nb], [nc, nd]] = node.absoluteTransform;
  const a = (rd * na - rb * nc) / determinant, b = (rd * nb - rb * nd) / determinant;
  const c = (-rc * na + ra * nc) / determinant, d = (-rc * nb + ra * nd) / determinant;
  const sx = Math.hypot(a, c), sy = Math.hypot(b, d);
  if (a * d - b * c <= 0) return 'unsupported-relative-affine: reflection-or-singular';
  if (Math.abs(a * b + c * d) > 1e-5 * sx * sy) return 'unsupported-relative-affine: skew';
  if (Math.abs(sx - sy) > 1e-5 * Math.max(sx, sy)) return 'unsupported-relative-affine: nonuniform-scale';
  return undefined;
}

function sendOutput(output: object, frameName: string, requestId: string, warnings: string[]) {
  const jsonStr = JSON.stringify(output);
  const CHUNK_SIZE = 1024 * 1024;
  if (jsonStr.length > CHUNK_SIZE) {
    const total = Math.ceil(jsonStr.length / CHUNK_SIZE);
    for (let index = 0; index < total; index++) {
      figma.ui.postMessage({type: 'export-chunk', requestId, chunk: jsonStr.slice(index * CHUNK_SIZE, (index + 1) * CHUNK_SIZE), index, total});
    }
    figma.ui.postMessage({type: 'export-chunks-done', requestId, total, frameName, warnings});
  } else {
    figma.ui.postMessage({type: 'export-complete', requestId, data: jsonStr, frameName, warnings});
  }
}

// --- Plugin entry point ---

function isExportFrame(node: SceneNode): boolean {
  return !node.removed && ['FRAME', 'COMPONENT', 'INSTANCE'].includes(node.type);
}

function pageFrames(): SceneNode[] {
  const result: SceneNode[] = [];
  function visit(node: SceneNode) {
    if (isExportFrame(node)) result.push(node);
    else if ('children' in node) node.children.forEach(visit);
  }
  figma.currentPage.children.forEach(visit);
  // A nested frame explicitly selected by the user remains available.
  for (const node of figma.currentPage.selection) {
    if (isExportFrame(node) && !result.some(n => n.id === node.id)) result.push(node);
  }
  return result;
}

function frameInfo(frame: SceneNode) {
  let nodes = 0, text = 0, assets = 0, mixedRuns = 0, missingFonts = 0, missingFontRasterAssets = 0, unsupportedStyles = 0;
  const warnings: string[] = [];
  const flowIds = flowContainerIds(frame as any);
  const mixedExamples: string[] = [], missingExamples: string[] = [], unsupportedExamples: string[] = [];
  const exampleLimit = 5;
  function example(target: string[], node: SceneNode, reason: string) {
    if (target.length < exampleLimit) target.push(`[${node.id}] ${node.name.slice(0, 100)}: ${reason}`);
  }
  function addWarning(count: number, label: string, examples: string[], guidance: string) {
    if (!count) return;
    warnings.push(`${count} ${label}. ${guidance}`, ...examples);
    if (count > examples.length) warnings.push(`${count - examples.length} more ${label}; see the full export metadata and plan.`);
  }
  function visit(node: SceneNode, covered = false) {
    if (!node.visible) return;
    nodes++;
    const cls = classifyNodeForExport(node, flowIds.has(node.id));
    const flowStyle = node !== frame && flowIds.has(node.id)
      ? unsupportedFlowContainerStyle(node, node as any, frame) : undefined;
    const segments = node.type === 'TEXT' ? getTextSegments(node) : [];
    const affine = node.type === 'TEXT' ? unsupportedTextTransform(node, frame) : undefined;
    const styleApproximation = node.type === 'TEXT' ? unsupportedTextRuns(segments.map(segment => ({
      style: textStyle(node, getTextProperties(node, segment), segment), fills: segment.fills,
    }))) : undefined;
    const unsupported = affine || styleApproximation;
    const raster = node !== frame && (cls === 'image' || cls === 'image_group' || !!affine || !!flowStyle);
    if (raster && !covered) assets++;
    if (node.type === 'TEXT') {
      text++;
      if (segments.length > 1) {
        mixedRuns++;
        example(mixedExamples, node, `mixed-text-runs: ${segments.length} styled ranges`);
      }
      if (node.hasMissingFont === true && node.characters.length > 0) {
        missingFonts++;
        const fonts = [...new Set(segments.map(segment => `${segment.fontName.family} / ${segment.fontName.style}`))].slice(0, 5);
        example(missingExamples, node, `missing-font: Figma reports unavailable fonts; requested family/style: ${fonts.join('; ')}`);
        if (!covered && !raster) missingFontRasterAssets++;
      }
      if (unsupported) {
        unsupportedStyles++;
        example(unsupportedExamples, node, unsupported);
      }
    }
    if (flowStyle) {
      unsupportedStyles++;
      example(unsupportedExamples, node, flowStyle);
    }
    if ('effects' in node && node.effects.some(effect => effect.visible !== false)) {
      unsupportedStyles++;
      example(unsupportedExamples, node, `effects: ${node.effects.filter(effect => effect.visible !== false).map(effect => effect.type).slice(0, 4).join(', ')}; check converter support`);
    }
    if ('blendMode' in node && !['NORMAL', 'PASS_THROUGH'].includes(node.blendMode)) {
      unsupportedStyles++;
      example(unsupportedExamples, node, `blend-mode: ${node.blendMode}`);
    }
    if ('children' in node) node.children.forEach(child => visit(child, covered || raster));
  }
  visit(frame);
  addWarning(mixedRuns, 'text nodes use mixed styles', mixedExamples,
    'Text stays native and editable. Basic bold/italic/color spans are supported; other styles may be approximated. Inspect source runs and converter diagnostics.');
  addWarning(missingFonts, 'text nodes have missing fonts', missingExamples,
    'Native text proceeds with Android font fallback when matching fonts are unavailable. An optional font map can improve appearance; matching fonts are not required to export. The plugin does not select replacement fonts.');
  addWarning(unsupportedStyles, 'style features need geometry fallback or native style approximation', unsupportedExamples,
    'Inspect these node IDs and the export plan. Text style limitations stay editable with explicit approximation warnings; unsupported geometry still uses raster fallback.');
  return {id: frame.id, name: frame.name, width: frame.width, height: frame.height,
    counts: {nodes, text, assets, mixedRuns, missingFonts, missingFontRasterAssets, unsupportedStyles}, warnings};
}

figma.on('run', ({ command }: RunEvent) => {
  if (command !== 'export-frames') return;
  figma.showUI(__html__, {width: 440, height: 650});
  let exporting = false;
  let sequence = 0;
  const refresh = () => {
    if (exporting) return;
    try {
      figma.ui.postMessage({type: 'frame-list', frames: pageFrames().map(frameInfo),
        selectedIds: figma.currentPage.selection.filter(isExportFrame).map(n => n.id)});
    } catch (err) {
      figma.ui.postMessage({type: 'preflight-warning', message: `Frame information unavailable: ${String(err)}`});
    }
  };
  figma.on('selectionchange', refresh);
  let watchedPage = figma.currentPage;
  watchedPage.on('nodechange', refresh);
  figma.on('currentpagechange', () => {
    watchedPage.off('nodechange', refresh);
    watchedPage = figma.currentPage;
    watchedPage.on('nodechange', refresh);
    refresh();
  });
  figma.ui.onmessage = async (msg) => {
    if (msg.type === 'refresh-frames') { refresh(); return; }
    if (msg.type !== 'start-export' || exporting) return;
    exporting = true;
    const requestId = typeof msg.requestId === 'string' ? msg.requestId : `export-${++sequence}`;
    figma.ui.postMessage({type: 'export-started', requestId});
    const diagnostics: ExportDiagnostics = {stage: 'checking selection'};
    try {
      const available = pageFrames();
      const ids: string[] | undefined = Array.isArray(msg.frameIds) ? [...new Set<string>(msg.frameIds)] : undefined;
      const selected = ids ? ids.map(id => available.find(n => n.id === id))
        : [figma.currentPage.selection.find(isExportFrame)];
      if (!selected.length || selected.some(n => !n || !isExportFrame(n))) {
        throw new Error('Select a FRAME, COMPONENT, or INSTANCE, then retry.');
      }
      const scale = Number(msg.scale || 2);
      diagnostics.scale = scale;
      if (!Number.isFinite(scale) || scale <= 0 || scale > 4) throw new Error('Export scale must be between 0 and 4.');
      const frames: Record<string, any>[] = [];
      const componentCache = componentResolutionCache();
      const exportOptions: ExportOptions = {rasterizeMissingFonts: msg.exportOptions?.rasterizeMissingFonts === true};
      for (const frame of selected as SceneNode[]) {
        diagnostics.frame = describeNode(frame);
        frames.push(await exportFrame(frame, scale, diagnostics, componentCache, exportOptions));
      }
      const warnings = frames.flatMap(frame => frame._exportWarnings || []);
      const output = frames.length === 1 ? frames[0] : {
        _exportBatch: {schemaVersion: 1, exporterVersion: EXPORTER_VERSION}, _exportOptions: {...exportOptions}, frames,
      };
      diagnostics.stage = 'sending JSON to UI';
      sendOutput(output, frames.length === 1 ? selected[0]!.name : 'frames', requestId, warnings);
    } catch (err) {
      const details = formatExportError(err, diagnostics);
      console.error(`[Figma to Android Exporter]\n${details}`);
      figma.ui.postMessage({type: 'error', requestId, message: String(err), details});
    } finally {
      exporting = false;
    }
  };
  refresh();
});
