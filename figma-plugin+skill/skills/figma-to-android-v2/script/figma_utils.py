#!/usr/bin/env python3
"""Shared utilities for Figma-to-Android conversion pipeline.

Provides consistent node classification, naming, color conversion,
and XML generation used by fetch_figma.py, convert_to_android.py,
and render_preview.py.
"""

import os
import re
import math
import json

# --- Constants ---

MAX_DRAWABLE_NAME_LEN = 40
FIGMA_API_BATCH_SIZE = 80
DEFAULT_FONT_WEIGHT_BOLD_THRESHOLD = 700
DEFAULT_TEXT_SIZE_SP = 14

SHAPE_TYPES = frozenset([
    'VECTOR', 'BOOLEAN_OPERATION', 'STAR', 'LINE',
    'REGULAR_POLYGON', 'ELLIPSE',
])

CONTAINER_TYPES = frozenset([
    'FRAME', 'COMPONENT', 'INSTANCE', 'COMPONENT_SET', 'GROUP', 'SECTION',
])

# Node classification constants
CLASS_TEXT = 'text'
CLASS_IMAGE = 'image'
CLASS_IMAGE_GROUP = 'image_group'
CLASS_BACKGROUND = 'background'
CLASS_CONTAINER = 'container'
CLASS_SKIP = 'skip'


# --- String / ID utilities ---

def sanitize_id(name):
    """Convert a name to a valid Android resource identifier."""
    if not name:
        return ''
    s = name.lower()
    s = re.sub(r'[^a-z0-9_]+', '_', s)
    s = re.sub(r'^_+|_+$', '', s)
    s = re.sub(r'_+', '_', s)
    if s and s[0].isdigit():
        s = '_' + s
    return s


def clean_node_id(node_id):
    """Clean Figma node ID for use in filenames/identifiers.

    Lowercases the result so generated drawable filenames are valid
    Android resource names (which reject uppercase characters).
    """
    return node_id.replace(':', '_').replace(';', '_').lower()


def node_to_drawable_name(node):
    """Generate a consistent drawable name for a Figma node.

    Used by BOTH fetch (for filename) and convert (for XML reference).
    Must produce identical results for the same node.
    """
    name = sanitize_id(node.get('name', ''))
    nid = clean_node_id(node.get('id', ''))

    if name and len(name) <= MAX_DRAWABLE_NAME_LEN:
        return f"{name}_{nid}"
    return f"img_{nid}"


def escape_android_text(text):
    """Escape text for use in Android XML android:text attribute."""
    escapes = {'\\': r'\\', '\n': r'\n', '\t': r'\t', '\r': r'\u000d',
               '"': r'\"', "'": r"\'", '@': r'\@', '?': r'\?', ' ': r'\u0020'}
    escaped = ''.join(escapes.get(c, c) for c in text)
    return escaped.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;').replace('"', '&quot;')



def make_unique(base, existing_set):
    """Return a unique name by appending _N suffix if needed.

    Does NOT add the result to existing_set — caller must do that.
    """
    if base not in existing_set:
        return base
    counter = 2
    while f"{base}_{counter}" in existing_set:
        counter += 1
    return f"{base}_{counter}"


# --- Color utilities ---

def figma_color_to_hex(color):
    """Convert Figma RGBA (0-1 range) to Android hex color string (#RRGGBB or #AARRGGBB)."""
    r = min(255, max(0, int(round(color.get('r', 0) * 255))))
    g = min(255, max(0, int(round(color.get('g', 0) * 255))))
    b = min(255, max(0, int(round(color.get('b', 0) * 255))))
    a = min(255, max(0, int(round(color.get('a', 1) * 255))))
    if a >= 255:
        return f"#{r:02X}{g:02X}{b:02X}"
    return f"#{a:02X}{r:02X}{g:02X}{b:02X}"


def paint_color_to_hex(paint, color=None):
    color = dict(paint.get('color', {}) if color is None else color)
    color['a'] = color.get('a', 1) * paint.get('opacity', 1)
    return figma_color_to_hex(color)


def parse_android_color(color_str):
    """Parse Android hex color string to (R, G, B, A) tuple (0-255 each).

    Inverse of figma_color_to_hex. Supports #RRGGBB and #AARRGGBB.
    Returns None if invalid.
    """
    if not color_str or not color_str.startswith('#'):
        return None
    c = color_str.lstrip('#')
    if len(c) == 6:
        return (int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16), 255)
    elif len(c) == 8:
        return (int(c[2:4], 16), int(c[4:6], 16), int(c[6:8], 16), int(c[0:2], 16))
    return None


def parse_dp_value(s):
    """Extract integer value from Android dimension string like '12dp' or '14sp'.

    Returns 0 if parsing fails.
    """
    if not s:
        return 0
    m = re.match(r'(\d+)', s)
    return int(m.group(1)) if m else 0


# --- Figma node utilities ---

def get_visible(node, key):
    """Get list of visible items from a node property (fills, strokes, effects)."""
    return [f for f in node.get(key, []) if f.get('visible', True)]


def get_visible_fills(node):
    return get_visible(node, 'fills')


def get_visible_strokes(node):
    return get_visible(node, 'strokes')


def get_visible_effects(node):
    return get_visible(node, 'effects')


def has_text_descendant(node):
    """Check if any descendant (at any depth) is a visible TEXT node."""
    for child in node.get('children', []):
        if not child.get('visible', True):
            continue
        if child.get('type') == 'TEXT':
            return True
        if has_text_descendant(child):
            return True
    return False


def has_visual_content(node):
    """Check if a node or its descendants have any visible fills/strokes."""
    if not node.get('visible', True):
        return False
    if get_visible_fills(node) or get_visible_strokes(node):
        return True
    for child in node.get('children', []):
        if has_visual_content(child):
            return True
    return False


def count_nodes(node):
    """Count total nodes in a Figma tree."""
    c = 1
    for child in node.get('children', []):
        c += count_nodes(child)
    return c


# --- Node classification ---

def classify_node(node):
    """Classify how a Figma node should be handled in Android conversion.

    Returns one of the CLASS_* constants.
    """
    if not node.get('visible', True):
        return CLASS_SKIP

    node_type = node.get('type', '')
    fills = get_visible_fills(node)
    has_image_fill = any(f.get('type') == 'IMAGE' for f in fills)

    if node_type == 'TEXT':
        return CLASS_TEXT

    if has_image_fill:
        return CLASS_IMAGE

    if node_type in SHAPE_TYPES:
        return CLASS_IMAGE

    if node_type in CONTAINER_TYPES:
        visible_children = any(c.get('visible', True) for c in node.get('children', []))

        if not visible_children:
            if fills or get_visible_strokes(node):
                return CLASS_BACKGROUND
            return CLASS_SKIP

        if not has_text_descendant(node) and has_visual_content(node):
            return CLASS_IMAGE_GROUP

        return CLASS_CONTAINER

    if node_type == 'RECTANGLE':
        strokes = get_visible_strokes(node)
        if fills or strokes:
            return CLASS_BACKGROUND
        return CLASS_SKIP

    return CLASS_SKIP


# --- Export node collection ---

# Patterns that identify system/status bar components in Figma designs.
# These should be skipped because Android renders its own system UI.
STATUS_BAR_PATTERNS = ('status-bar', 'statusbar', 'status bar',
                       'status-white', 'status-dark', 'status-black',
                       'status / dark', 'status / light',
                       'navbar/overview/bars/status',
                       'android status bar',
                       'system-bar', 'systembar', 'system bar')


def is_status_bar_node(node):
    """Check if a node represents a Figma status bar / system UI mockup."""
    name = node.get('name', '').lower()
    return any(p in name for p in STATUS_BAR_PATTERNS)


def detect_action_bar_boundary(root_node):
    """Find a named, full-width toolbar with a plausible bounded height.

    Background/hero geometry alone is never sufficient to remove content.
    A toolbar may begin below a visible named status bar.
    """
    root_bb = root_node.get('absoluteBoundingBox', {})
    root_x = root_bb.get('x', 0)
    root_y = root_bb.get('y', 0)
    root_w = root_bb.get('width', 0)
    if root_w <= 0:
        return 0

    root_h = root_bb.get('height', 0)
    status_bottom = max((c.get('absoluteBoundingBox', {}).get('y', root_y) - root_y
                         + c.get('absoluteBoundingBox', {}).get('height', 0)
                         for c in root_node.get('children', [])
                         if c.get('visible', True) and is_status_bar_node(c)), default=0)
    for child in root_node.get('children', []):
        if not child.get('visible', True) or is_status_bar_node(child):
            continue
        name = re.sub(r'[^a-z0-9]', '', child.get('name', '').lower())
        if not any(word in name for word in ('toolbar', 'actionbar', 'appbar', 'navigationbar')):
            continue
        bb = child.get('absoluteBoundingBox', {})
        cy, ch = bb.get('y', root_y) - root_y, bb.get('height', 0)
        if (0 <= cy <= status_bottom + root_w * .05
                and 0 < ch <= root_w * .25 and cy + ch < root_h
                and bb.get('width', 0) >= root_w * .9):
            return cy + ch

    return 0


def is_in_action_bar(node, root_bounds, chrome_bottom):
    """Check if a node is within the action bar / chrome area."""
    if chrome_bottom <= 0:
        return False
    bb = node.get('absoluteBoundingBox')
    if not bb:
        return False
    cy = bb['y'] - root_bounds['y']
    ch = bb['height']
    # Element is in chrome if its bottom edge is within the chrome boundary
    return (cy + ch) <= chrome_bottom


def collect_export_nodes(root_node):
    """Walk the tree and collect nodes that need image export.

    Returns list of (node, drawable_name) tuples.
    If a group is classified as IMAGE_GROUP, exports the group and skips children.
    Includes status bar assets so conversion can later choose to retain them.
    """
    exports = []

    def walk(node, depth=0):
        if not node.get('visible', True):
            return

        if depth == 0:
            for child in node.get('children', []):
                walk(child, depth + 1)
            return

        cls = classify_node(node)

        if cls in (CLASS_IMAGE, CLASS_IMAGE_GROUP):
            exports.append((node, node_to_drawable_name(node)))
            # Don't recurse — leaf shape or single-image group

        elif cls in (CLASS_CONTAINER, CLASS_BACKGROUND):
            for child in node.get('children', []):
                walk(child, depth + 1)

    walk(root_node)
    return exports


# --- Manifest building ---

def build_image_manifest(export_list):
    """Build image manifest dict from collect_export_nodes() output."""
    return {
        dname: {'node_id': node['id'], 'name': node.get('name', ''), 'type': node.get('type', '')}
        for node, dname in export_list
    }


def save_manifest(manifest, output_dir):
    """Write image_manifest.json and print summary."""
    path = os.path.join(output_dir, 'image_manifest.json')
    with open(path, 'w') as f:
        json.dump(manifest, f, indent=2, ensure_ascii=False)
    print(f"Image manifest: {path}")
    for dname, info in list(manifest.items())[:10]:
        print(f"  {dname} <- {info['type']}: {info['name']}")
    if len(manifest) > 10:
        print(f"  ... and {len(manifest) - 10} more")
    return path


def get_root_node(data, node_id=None):
    """Extract root node from figma data. Auto-detects node_id if single node."""
    node_ids = list(data.get('nodes', {}).keys())
    if not node_ids:
        raise ValueError("No nodes found in data")
    if node_id is None:
        if len(node_ids) != 1:
            raise ValueError(f"Multiple nodes found: {node_ids}. Specify node_id.")
        node_id = node_ids[0]
    node_data = data.get('nodes', {}).get(node_id)
    if not node_data or 'document' not in node_data:
        raise ValueError(f"Node {node_id} not found or has no document")
    return node_id, node_data['document']


# --- Text geometry ---

def relative_transform(root_transform, node_transform):
    """Return inverse(root) * node for Figma's row-major 2x3 affine matrices."""
    a, c, tx = root_transform[0]
    b, d, ty = root_transform[1]
    det = a*d-b*c
    if not math.isfinite(det) or abs(det) < 1e-10:
        raise ValueError('Root absoluteTransform is singular')
    inv = ((d/det, -c/det), (-b/det, a/det))
    n = node_transform
    return [[inv[r][0]*n[0][j]+inv[r][1]*n[1][j] for j in range(2)] +
            [inv[r][0]*(n[0][2]-tx)+inv[r][1]*(n[1][2]-ty)] for r in range(2)]


def quarter_turn_geometry(root_transform, node_transform, local_size):
    """Unrotated local box and rotation in root coordinates; reject scale/skew/reflection."""
    m = relative_transform(root_transform, node_transform)
    a, c, tx = m[0]
    b, d, ty = m[1]
    angle = round(math.degrees(math.atan2(b, a))/90)*90
    rad = math.radians(angle)
    expected = (math.cos(rad), -math.sin(rad), math.sin(rad), math.cos(rad))
    if any(abs(v-e) > 1e-5 for v, e in zip((a,c,b,d), expected)):
        raise ValueError('unsupported affine text transform (scale, skew, reflection or non-quarter rotation); rasterize and re-export')
    w, h = local_size['width'], local_size['height']
    cx, cy = a*w/2+c*h/2+tx, b*w/2+d*h/2+ty
    return {'x': cx-w/2, 'y': cy-h/2, 'width': w, 'height': h, 'rotation': angle % 360}


def validated_text_runs(node):
    """Validate exact contiguous UTF-16 ranges, including surrogate-pair boundaries."""
    if 'textRuns' not in node:
        return None
    text = node.get('characters', '')
    encoded = text.encode('utf-16-le')
    offset = 0
    for run in node['textRuns']:
        start, end = run.get('start'), run.get('end')
        if (type(start) is not int or type(end) is not int or start != offset
                or end <= start or end*2 > len(encoded)):
            raise ValueError(f"Node {node.get('id')}: invalid contiguous UTF-16 textRuns range")
        try:
            fragment = encoded[start*2:end*2].decode('utf-16-le')
        except UnicodeDecodeError as exc:
            raise ValueError(f"Node {node.get('id')}: textRuns splits a UTF-16 surrogate pair") from exc
        if fragment != run.get('characters'):
            raise ValueError(f"Node {node.get('id')}: textRuns characters do not match UTF-16 range")
        offset = end
    if offset*2 != len(encoded):
        raise ValueError(f"Node {node.get('id')}: textRuns does not cover characters")
    return node['textRuns']


# --- Android XML generation ---

def _shape_details(corner_radius_dp=0, stroke_color=None, stroke_width_dp=0, corner_radii_dp=None):
    lines = []
    if corner_radii_dp is not None:
        names = ('topLeftRadius', 'topRightRadius', 'bottomRightRadius', 'bottomLeftRadius')
        attrs = ' '.join(f'android:{name}="{radius:g}dp"' for name, radius in zip(names, corner_radii_dp))
        lines.append(f'    <corners android:radius="1dp" {attrs} />')
    elif corner_radius_dp > 0:
        lines.append(f'    <corners android:radius="{corner_radius_dp:g}dp" />')
    if stroke_color and stroke_width_dp > 0:
        lines.append(f'    <stroke android:width="{stroke_width_dp:g}dp" android:color="{stroke_color}" />')
    return lines


def generate_gradient_xml(fill, corner_radius_dp=0, stroke_color=None, stroke_width_dp=0,
                          corner_radii_dp=None, width=0, height=0, scale=1, node_id='unknown'):
    """Native circular radial gradients; linear angles retain the 45-degree approximation."""
    stops = fill.get('gradientStops', [])
    radial = fill.get('type') == 'GRADIENT_RADIAL'
    def unsupported():
        raise ValueError(f'Node {node_id}: unsupported radial gradient; rasterize this node and re-export it as a PNG image.')
    if len(stops) < 2:
        if radial:
            unsupported()
        return None
    parts = [f'        android:startColor="{paint_color_to_hex(fill, stops[0].get("color", {}))}"',
             f'        android:endColor="{paint_color_to_hex(fill, stops[-1].get("color", {}))}"']
    handles = fill.get('gradientHandlePositions', [])
    if radial:
        try:
            if not all(math.isfinite(n) and n > 0 for n in (width, height, scale)):
                unsupported()
            if len(handles) != 3 or len(stops) not in (2, 3):
                unsupported()
            expected = [0, 1] if len(stops) == 2 else [0, .5, 1]
            if any(abs(stop.get('position', -1) - pos) > 1e-6 for stop, pos in zip(stops, expected)):
                unsupported()
            coords = [(float(h['x']), float(h['y'])) for h in handles]
            if not all(math.isfinite(v) for h in coords for v in h):
                unsupported()
            cx, cy = coords[0]
            u = ((coords[1][0]-cx)*width, (coords[1][1]-cy)*height)
            v = ((coords[2][0]-cx)*width, (coords[2][1]-cy)*height)
            ru, rv = math.hypot(*u), math.hypot(*v)
            if (not all(math.isfinite(n) for n in (ru, rv)) or not 0 <= cx <= 1 or not 0 <= cy <= 1 or min(ru, rv) <= 0
                    or abs(ru-rv) > max(ru,rv)*1e-4
                    or abs(u[0]*v[0]+u[1]*v[1]) > ru*rv*1e-4):
                unsupported()
            parts += ['        android:type="radial"', f'        android:centerX="{cx:g}"',
                      f'        android:centerY="{cy:g}"', f'        android:gradientRadius="{ru/scale:g}dp"']
        except (KeyError, TypeError, OverflowError, ValueError):
            unsupported()
    else:
        angle = 0
        if len(handles) >= 2:
            dx = handles[1].get('x', 0)-handles[0].get('x', 0)
            dy = handles[1].get('y', 0)-handles[0].get('y', 0)
            angle = (round(math.degrees(math.atan2(-dy, dx))/45)*45) % 360
        parts += ['        android:type="linear"', f'        android:angle="{angle}"']
    if len(stops) >= 3:
        parts.append(f'        android:centerColor="{paint_color_to_hex(fill, stops[len(stops)//2].get("color", {}))}"')
    lines = ['<?xml version="1.0" encoding="utf-8"?>',
             '<shape xmlns:android="http://schemas.android.com/apk/res/android">',
             '    <gradient\n' + '\n'.join(parts) + ' />']
    lines += _shape_details(corner_radius_dp, stroke_color, stroke_width_dp, corner_radii_dp)
    return '\n'.join(lines + ['</shape>'])


def generate_solid_shape_xml(color_hex, corner_radius_dp=0, stroke_color=None,
                             stroke_width_dp=0, corner_radii_dp=None):
    lines = ['<?xml version="1.0" encoding="utf-8"?>',
             '<shape xmlns:android="http://schemas.android.com/apk/res/android">',
             f'    <solid android:color="{color_hex}" />']
    lines += _shape_details(corner_radius_dp, stroke_color, stroke_width_dp, corner_radii_dp)
    return '\n'.join(lines + ['</shape>'])
