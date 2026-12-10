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
  for (const [key, weight] of FONT_WEIGHT_ENTRIES) {
    if (style.includes(key)) return weight;
  }
  return 400;
}

function getTextProperties(node: TextNode) {
  // Styled segments provide concrete values without casting range results that
  // may still be figma.mixed. Empty text has no character range to query.
  const first = node.characters.length > 0
    ? node.getStyledTextSegments(['fontName', 'fontSize', 'letterSpacing', 'lineHeight', 'fills'], 0, 1)[0]
    : undefined;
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
    delete clone.gradientTransform;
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
  opacity?: number;
  blendMode?: string;
  absoluteBoundingBox: {
    x: number;
    y: number;
    width: number;
    height: number;
  };
  absoluteRenderBounds?: { x: number; y: number; width: number; height: number } | null;
  fills?: object[];
  strokes?: object[];
  strokeWeight?: number;
  strokeAlign?: string;
  cornerRadius?: number;
  rectangleCornerRadii?: number[];
  effects?: object[];
  clipsContent?: boolean;
  layoutMode?: string;
  characters?: string;
  style?: {
    fontFamily: string;
    fontPostScriptName: string;
    fontWeight: number;
    fontSize: number;
    textAlignHorizontal: string;
    textAlignVertical: string;
    letterSpacing: number;
    lineHeightPx: number;
    lineHeightUnit: string;
  };
  children?: SerializedNode[];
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
  const textProperties = node.type === 'TEXT' ? getTextProperties(node) : undefined;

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

    const { fontSize, fontName, letterSpacing, lineHeight } = textProperties!;

    const textAlignH = textNode.textAlignHorizontal;
    const textAlignV = textNode.textAlignVertical;

    const letterSpacingValue = letterSpacing.unit === 'PIXELS'
      ? letterSpacing.value
      : (letterSpacing.unit === 'PERCENT' ? letterSpacing.value / 100 * fontSize : 0);

    let lineHeightPx: number;
    let lineHeightUnit: string;
    if (lineHeight.unit === 'PIXELS') {
      lineHeightPx = lineHeight.value;
      lineHeightUnit = 'PIXELS';
    } else if (lineHeight.unit === 'PERCENT') {
      lineHeightPx = fontSize * lineHeight.value / 100;
      lineHeightUnit = 'FONT_SIZE_%';
    } else {
      lineHeightPx = fontSize * 1.2;
      lineHeightUnit = 'INTRINSIC_%';
    }

    result.style = {
      fontFamily: fontName.family,
      fontPostScriptName: `${fontName.family}-${fontName.style.replace(/\s+/g, '')}`,
      fontWeight: parseFontWeight(fontName),
      fontSize,
      textAlignHorizontal: textAlignH,
      textAlignVertical: textAlignV,
      letterSpacing: letterSpacingValue,
      lineHeightPx,
      lineHeightUnit,
    };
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

// --- Main export logic ---

async function exportFrame(frameNode: SceneNode, exportScale: number = 2, diagnostics: ExportDiagnostics = { stage: 'serializing nodes' }) {
  diagnostics.stage = 'serializing nodes';
  figma.ui.postMessage({ type: 'progress', message: 'Serializing nodes...' });

  // Single-pass: serialize + count + collect export entries
  const exportEntries: ExportEntry[] = [];
  const { serialized: document, count: nodeCount } = serializeAndCollect(frameNode, 0, exportEntries, diagnostics);
  diagnostics.node = undefined;
  diagnostics.stage = 'exporting images';

  // Export images with bounded concurrency
  const exportedImages: Record<string, string> = {};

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
  const warnings: string[] = [];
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
    name: figma.root.name,
    nodes: {
      [frameNode.id]: {
        document,
      },
    },
    _exportedImages: exportedImages,
  };
  if (frameScreenshot) {
    output._frameScreenshot = frameScreenshot;
  }
  if (warnings.length) output._exportWarnings = warnings;

  // No indent — saves ~30% size on base64-heavy payloads
  const jsonStr = JSON.stringify(output);

  figma.ui.postMessage({
    type: 'progress',
    message: `Done! JSON size: ${(jsonStr.length / 1024 / 1024).toFixed(1)} MB. Preparing download...`,
  });

  // Send to UI for download — split into chunks if large
  diagnostics.stage = 'sending JSON to UI';
  const CHUNK_SIZE = 1024 * 1024; // 1MB chunks
  if (jsonStr.length > CHUNK_SIZE) {
    const totalChunks = Math.ceil(jsonStr.length / CHUNK_SIZE);
    for (let i = 0; i < totalChunks; i++) {
      figma.ui.postMessage({
        type: 'export-chunk',
        chunk: jsonStr.slice(i * CHUNK_SIZE, (i + 1) * CHUNK_SIZE),
        index: i,
        total: totalChunks,
      });
    }
    figma.ui.postMessage({
      type: 'export-chunks-done',
      total: totalChunks,
      frameName: frameNode.name,
      warnings,
    });
  } else {
    figma.ui.postMessage({
      type: 'export-complete',
      data: jsonStr,
      frameName: frameNode.name,
      warnings,
    });
  }
}

// --- Plugin entry point ---

figma.on('run', ({ command }: RunEvent) => {
  if (command === 'export-frames') {
    const selection = figma.currentPage.selection;

    if (selection.length === 0) {
      figma.notify('Please select a frame to export.');
      figma.closePlugin();
      return;
    }

    const frame = selection.find(
      n => n.type === 'FRAME' || n.type === 'COMPONENT' || n.type === 'INSTANCE'
    );

    if (!frame) {
      figma.notify('Please select a FRAME, COMPONENT, or INSTANCE node.');
      figma.closePlugin();
      return;
    }

    figma.showUI(__html__, { width: 400, height: 240 });
    let exporting = false;
    figma.ui.onmessage = async (msg) => {
      if (msg.type !== 'start-export' || exporting) return;
      exporting = true;
      const diagnostics: ExportDiagnostics = { stage: 'checking selection' };
      try {
        // Read the current selection for retries after deletion or reselection.
        const selected = figma.currentPage.selection.find(n => !n.removed && (
          n.type === 'FRAME' || n.type === 'COMPONENT' || n.type === 'INSTANCE'
        ));
        if (!selected) throw new Error('Select a FRAME, COMPONENT, or INSTANCE, then retry.');
        diagnostics.frame = describeNode(selected);
        const scale = Number(msg.scale || 2);
        diagnostics.scale = scale;
        if (!Number.isFinite(scale) || scale <= 0) throw new Error('Export scale must be positive.');
        await exportFrame(selected, scale, diagnostics);
      } catch (err) {
        const details = formatExportError(err, diagnostics);
        console.error(`[Figma to Android Exporter]\n${details}`);
        figma.ui.postMessage({ type: 'error', message: String(err), details });
      } finally {
        exporting = false;
      }
    };
  }
});
