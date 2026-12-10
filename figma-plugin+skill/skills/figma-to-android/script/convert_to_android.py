#!/usr/bin/env python3
"""Convert Figma JSON data to Android ConstraintLayout XML + drawable resources."""

import os
import sys
import json
import argparse

# Ensure figma_utils is importable regardless of CWD
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from figma_utils import (
    sanitize_id, clean_node_id, node_to_drawable_name, escape_android_text,
    paint_color_to_hex, get_visible_fills, get_visible_strokes,
    get_visible_effects, classify_node, make_unique,
    is_status_bar_node, detect_action_bar_boundary, is_in_action_bar,
    CLASS_TEXT, CLASS_IMAGE, CLASS_IMAGE_GROUP,
    CLASS_BACKGROUND, CLASS_CONTAINER,
    DEFAULT_FONT_WEIGHT_BOLD_THRESHOLD, DEFAULT_TEXT_SIZE_SP,
    generate_gradient_xml, generate_solid_shape_xml,
)


class FigmaToAndroidConverter:
    def __init__(self, figma_data, node_id, base_width_dp=360,
                 include_statusbar=False, include_actionbar=False):
        self.figma_data = figma_data
        self.node_id = node_id
        self.include_statusbar = include_statusbar
        self.include_actionbar = include_actionbar

        node_data = figma_data.get('nodes', {}).get(node_id)
        if not node_data or 'document' not in node_data:
            raise ValueError(f"Node {node_id} not found or has no document")

        self.root = node_data['document']
        self.root_bounds = self.root.get('absoluteBoundingBox')
        if not self.root_bounds:
            raise ValueError(f"Root node has no absoluteBoundingBox")

        self.root_w = self.root_bounds.get('width', 0)
        self.root_h = self.root_bounds.get('height', 0)

        if base_width_dp <= 0 or self.root_w <= 0:
            raise ValueError(f"Invalid dimensions: frame_w={self.root_w}, base_dp={base_width_dp}")

        self.scale = self.root_w / base_width_dp
        self.base_width_dp = base_width_dp

        # Detect chrome areas for exclusion
        self.chrome_bottom = 0.0
        if not include_actionbar:
            self.chrome_bottom = detect_action_bar_boundary(self.root)

        # Effective layout area: frame minus excluded chrome
        self.content_top = self.chrome_bottom if not include_actionbar else 0.0
        if not include_statusbar:
            # Find status bar height to include in content_top
            for child in self.root.get('children', []):
                if child.get('visible', True) and is_status_bar_node(child):
                    sb = child.get('absoluteBoundingBox', {})
                    sb_bottom = (sb.get('y', 0) - self.root_bounds['y']) + sb.get('height', 0)
                    self.content_top = max(self.content_top, sb_bottom)

        self.retained_statusbar = include_statusbar and any(
            c.get('visible', True) and is_status_bar_node(c) for c in self.root.get('children', []))
        if self.retained_statusbar:
            # A retained top bar prevents contiguous top cropping; leave toolbar space blank.
            self.content_top = 0.0

        self.effective_h = self.root_h - self.content_top
        if self.effective_h <= 0:
            raise ValueError('Excluded chrome leaves no content height; check status/action bar bounds or use --include-statusbar / --include-actionbar.')
        self.base_height_dp = self.effective_h / self.scale

        self.h_guidelines = {}
        self.v_guidelines = {}
        self.collected_views = []
        self.drawables = {}
        self.used_ids = set()

    def convert(self):
        """Main entry point. Returns (layout_xml, drawables_dict)."""
        if self.content_top and get_visible_fills(self.root):
            self.collected_views.append({'node': self.root, 'x': 0, 'y': self.content_top,
                'width': self.root_w, 'height': self.effective_h, 'opacity': 1,
                'render_as': 'background', 'background_crop_dp': self.content_top / self.scale,
                'decorative_root_background': True})
        self._walk_tree(self.root, depth=0)
        return self._generate_layout_xml(), self.drawables

    def build_layout_meta(self):
        """Build metadata describing excluded chrome for the preview app.

        Returns a dict that an app integration can use to set up the Activity
        chrome (Toolbar, background, tabs) around the content layout.
        """
        meta = {
            'frame': {
                'width_px': self.root_w,
                'height_px': self.root_h,
                'width_dp': self.base_width_dp,
                'scale': self.scale,
            },
            'content_top_px': self.content_top,
            'statusbar_excluded': not self.include_statusbar,
            'actionbar_excluded': not self.include_actionbar,
            'retained_statusbar_preserves_viewport': bool(self.retained_statusbar and self.chrome_bottom),
        }

        # Extract action bar info from excluded chrome elements
        if not self.include_actionbar and self.chrome_bottom > 0:
            ab_info = {'height_dp': int(round(self.chrome_bottom / self.scale))}

            # Find title text and background within the action bar area
            for child in self.root.get('children', []):
                if not child.get('visible', True):
                    continue
                if is_status_bar_node(child):
                    continue
                bb = child.get('absoluteBoundingBox')
                if not bb:
                    continue
                cy = bb['y'] - self.root_bounds['y']
                if (cy + bb['height']) > self.chrome_bottom:
                    continue

                # Title text
                if child.get('type') == 'TEXT':
                    ab_info['title'] = child.get('characters', '')
                    style = child.get('style', {})
                    ab_info['title_size_sp'] = round(style.get('fontSize', 80) / self.scale)
                    fills = get_visible_fills(child)
                    text_fills = [f for f in fills if f.get('type') == 'SOLID']
                    if text_fills:
                        ab_info['title_color'] = paint_color_to_hex(text_fills[0])

                # Background bar (full-width visual element)
                node_type = child.get('type', '')
                cw = bb['width']
                if cw >= self.root_w * 0.90 and node_type in ('VECTOR', 'RECTANGLE'):
                    fills = get_visible_fills(child)
                    if fills:
                        f = fills[0]
                        if f.get('type') == 'SOLID':
                            ab_info['background_color'] = paint_color_to_hex(f)
                        elif f.get('type') in ('GRADIENT_LINEAR', 'GRADIENT_RADIAL'):
                            stops = f.get('gradientStops', [])
                            if len(stops) >= 2:
                                ab_info['background_gradient'] = {
                                    'start': paint_color_to_hex(f, stops[0]['color']),
                                    'end': paint_color_to_hex(f, stops[-1]['color']),
                                }

            meta['actionbar'] = ab_info

        # Extract tab bar info (elements between chrome_bottom and content area)
        # Only meaningful when actionbar is excluded — tabs sit just below it
        if not self.include_actionbar and self.chrome_bottom > 0:
            tab_items = []
            for child in self.root.get('children', []):
                if child.get('type') != 'TEXT' or not child.get('visible', True):
                    continue
                bb = child.get('absoluteBoundingBox')
                if not bb:
                    continue
                cy = bb['y'] - self.root_bounds['y']
                # Tabs are text elements between action bar bottom and content area
                if self.chrome_bottom <= cy < self.chrome_bottom + self.root_w * 0.20:
                    text = child.get('characters', '').strip()
                    if text and len(text) < 30:
                        tab_items.append(text)

            if tab_items:
                meta['tabs'] = tab_items

        return meta

    def _recurse_children(self, node, depth, ancestor_alpha=1, status_context=False):
        """Recurse into children — single recursion point."""
        for child in node.get('children', []):
            self._walk_tree(child, depth + 1, ancestor_alpha, status_context)

    def _walk_tree(self, node, depth=0, ancestor_alpha=1, status_context=False):
        """Walk the Figma tree with intelligent classification."""
        if not node.get('visible', True):
            return

        status_context = status_context or (depth > 0 and is_status_bar_node(node))
        combined_alpha = ancestor_alpha * node.get('opacity', 1)
        if depth > 0:
            # Skip Figma status bar mockups (unless --include-statusbar)
            if not self.include_statusbar and status_context:
                return
            # Skip action bar / chrome elements (unless --include-actionbar)
            if not self.include_actionbar and self.chrome_bottom > 0 and not status_context:
                if is_in_action_bar(node, self.root_bounds, self.chrome_bottom):
                    return

        if depth == 0:
            self._recurse_children(node, depth, 1, status_context)
            return

        cls = classify_node(node)
        bounds = (node.get('absoluteRenderBounds') if cls in (CLASS_IMAGE, CLASS_IMAGE_GROUP) else None) or node.get('absoluteBoundingBox')
        if not bounds:
            self._recurse_children(node, depth, combined_alpha, status_context)
            return

        bw = bounds.get('width', 0)
        bh = bounds.get('height', 0)

        # Zero-height lines with strokeWeight: use stroke as effective height
        if bh <= 0:
            stroke_w = node.get('strokeWeight', 0)
            if stroke_w > 0:
                bh = stroke_w
            elif node.get('type') in ('GROUP', 'FRAME'):
                max_stroke = max((c.get('strokeWeight', 0)
                                  for c in node.get('children', [])), default=0)
                if max_stroke > 0:
                    bh = max_stroke

        if bw <= 0 or bh <= 0:
            self._recurse_children(node, depth, combined_alpha, status_context)
            return

        view_base = {
            'node': node,
            'x': bounds['x'] - self.root_bounds['x'],
            'y': bounds['y'] - self.root_bounds['y'],
            'width': bw,
            'height': bh,
            'opacity': ancestor_alpha if cls in (CLASS_IMAGE, CLASS_IMAGE_GROUP) else combined_alpha,
        }

        if cls == CLASS_TEXT:
            self.collected_views.append({**view_base, 'render_as': 'text'})

        elif cls in (CLASS_IMAGE, CLASS_IMAGE_GROUP):
            self.collected_views.append({
                **view_base,
                'render_as': 'image',
                'drawable_name': node_to_drawable_name(node),
            })

        elif cls == CLASS_BACKGROUND:
            if get_visible_fills(node) or get_visible_strokes(node):
                self.collected_views.append({**view_base, 'render_as': 'background'})

        elif cls == CLASS_CONTAINER:
            if get_visible_fills(node) or get_visible_strokes(node):
                self.collected_views.append({**view_base, 'render_as': 'background'})
            self._recurse_children(node, depth, combined_alpha, status_context)

    def _make_unique_id(self, base_id):
        uid = make_unique(base_id, self.used_ids)
        self.used_ids.add(uid)
        return uid

    def _make_unique_drawable_name(self, base_name):
        return make_unique(base_name, self.drawables)

    def _generate_view_id(self, view_info):
        node = view_info['node']
        render_as = view_info['render_as']
        name = node.get('name', '')

        prefix = {'text': 'tv', 'image': 'iv'}.get(render_as, 'view')
        content = (node.get('characters', name) if render_as == 'text' else name)[:25]
        suffix = sanitize_id(content)
        fig_id = clean_node_id(node['id'])

        base_id = f"{prefix}_{suffix}_{fig_id}" if suffix else f"{prefix}_{fig_id}"
        return self._make_unique_id(base_id)

    def _get_or_create_guideline(self, percent, orientation):
        pct = max(0.0, round(percent, 6))
        pct_str = f"{pct:.6f}"
        guidelines = self.h_guidelines if orientation == 'horizontal' else self.v_guidelines
        prefix = 'gl_h' if orientation == 'horizontal' else 'gl_v'

        if pct_str not in guidelines:
            guidelines[pct_str] = f"{prefix}_{int(round(pct * 1000000))}"
        return guidelines[pct_str]

    def _build_text_attrs(self, node):
        attrs = []
        fills = get_visible_fills(node)
        style = node.get('style', {})
        text = node.get('characters', '')

        attrs.append(f'        android:text="{escape_android_text(text)}"')

        font_size = style.get('fontSize', DEFAULT_TEXT_SIZE_SP)
        if 'fontSize' in style:
            attrs.append(f'        android:textSize="{round(font_size / self.scale)}sp"')

        text_fills = [f for f in fills if f.get('type') == 'SOLID']
        if text_fills:
            attrs.append(f'        android:textColor="{paint_color_to_hex(text_fills[0])}"')

        if style.get('fontWeight', 400) >= DEFAULT_FONT_WEIGHT_BOLD_THRESHOLD:
            attrs.append('        android:textStyle="bold"')

        # Disable Android's extra font padding for tighter, Figma-like rendering
        attrs.append('        android:includeFontPadding="false"')

        h_map = {'LEFT': 'start', 'CENTER': 'center_horizontal', 'RIGHT': 'end'}
        v_map = {'TOP': 'top', 'CENTER': 'center_vertical', 'BOTTOM': 'bottom'}
        gravity = []
        h_a = style.get('textAlignHorizontal', 'LEFT')
        v_a = style.get('textAlignVertical', 'TOP')
        if h_a in h_map:
            gravity.append(h_map[h_a])
        if v_a in v_map:
            gravity.append(v_map[v_a])
        if gravity:
            attrs.append(f'        android:gravity="{"|".join(gravity)}"')

        letter_spacing = style.get('letterSpacing', 0)
        if letter_spacing and font_size:
            em = letter_spacing / font_size
            if abs(em) > 0.001:
                attrs.append(f'        android:letterSpacing="{em:.3f}"')

        # Only add lineSpacingExtra for multi-line text (explicit newlines,
        # auto-height text boxes, or fixed-width boxes that can wrap)
        auto_resize = style.get('textAutoResize', '')
        is_multiline = ('\n' in text or auto_resize == 'HEIGHT'
                        or auto_resize in ('NONE', 'TRUNCATE'))
        line_height = style.get('lineHeightPx')
        if is_multiline and line_height and font_size and line_height > font_size:
            extra = round((line_height - font_size) / self.scale)
            if extra > 0:
                attrs.append(f'        android:lineSpacingExtra="{extra}dp"')

        return attrs

    def _build_image_attrs(self, view_info):
        # Full-width images (≥95% of frame width) use fitXY to stretch-fill
        # without aspect-ratio gaps. Narrower images keep fitCenter.
        is_full_width = view_info['width'] >= self.root_w * 0.95
        scale_type = 'fitXY' if is_full_width else 'fitCenter'
        return [
            f'        android:src="@drawable/{view_info.get("drawable_name", "")}"',
            f'        android:scaleType="{scale_type}"',
        ]

    def _build_background_attrs(self, node, view_id, crop_top_dp=0):
        fills, strokes = get_visible_fills(node), get_visible_strokes(node)
        radius = node.get('cornerRadius', 0) / self.scale
        radii = node.get('rectangleCornerRadii')
        radii = [r / self.scale for r in radii] if radii is not None else None
        stroke = next((p for p in strokes if p.get('type') == 'SOLID'), None)
        stroke_color = paint_color_to_hex(stroke) if stroke else None
        stroke_width = node.get('strokeWeight', 1) / self.scale if stroke else 0
        if not fills and not stroke:
            return []
        fill = fills[0] if fills else {'type': 'SOLID', 'color': {'a': 0}}
        kind = fill.get('type')
        if kind == 'SOLID' and not (radius or radii is not None or stroke):
            return [f'        android:background="{paint_color_to_hex(fill)}"']
        if kind == 'SOLID':
            xml = generate_solid_shape_xml(paint_color_to_hex(fill), radius, stroke_color, stroke_width, radii)
        elif kind in ('GRADIENT_LINEAR', 'GRADIENT_RADIAL'):
            bounds = node.get('absoluteBoundingBox', {})
            xml = generate_gradient_xml(fill, radius, stroke_color, stroke_width, radii,
                                        bounds.get('width', 0), bounds.get('height', 0), self.scale, node.get('id'))
        else:
            return []
        if not xml:
            return []
        name = self._make_unique_drawable_name(f"bg_{sanitize_id(node.get('name', view_id))}")
        self.drawables[name] = xml
        if crop_top_dp:
            # Inset the drawable, not the View. Its bottom remains attached to
            # the content viewport even when the host has a different height.
            cropped_name = self._make_unique_drawable_name(name + '_cropped')
            self.drawables[cropped_name] = (
                '<?xml version="1.0" encoding="utf-8"?>\n'
                '<inset xmlns:android="http://schemas.android.com/apk/res/android"\n'
                f'    android:drawable="@drawable/{name}" android:insetTop="{-crop_top_dp:g}dp" />')
            name = cropped_name
        return [f'        android:background="@drawable/{name}"']

    def _emit_guidelines(self, lines, orientation, guidelines):
        label = "Vertical" if orientation == "vertical" else "Horizontal"
        lines.append(f'    <!-- {label} Guidelines -->')
        for pct_str in sorted(guidelines.keys()):
            gid = guidelines[pct_str]
            lines.append(
                f'    <androidx.constraintlayout.widget.Guideline\n'
                f'        android:id="@+id/{gid}"\n'
                f'        android:layout_width="wrap_content"\n'
                f'        android:layout_height="wrap_content"\n'
                f'        android:orientation="{orientation}"\n'
                f'        app:layout_constraintGuide_percent="{pct_str}" />')
            lines.append('')

    def _generate_layout_xml(self):
        view_xmls = []

        for view_info in self.collected_views:
            x_pct = max(0, view_info['x'] / self.root_w)
            adj_y = view_info['y'] - self.content_top
            y_pct = max(0, adj_y / self.effective_h)
            w_pct = view_info['width'] / self.root_w
            h_pct = view_info['height'] / self.effective_h

            h_guide = self._get_or_create_guideline(y_pct, 'horizontal')
            v_guide = self._get_or_create_guideline(x_pct, 'vertical')

            view_id = self._generate_view_id(view_info)
            render_as = view_info['render_as']

            tag = {'text': 'TextView', 'image': 'ImageView'}.get(render_as, 'View')

            # For top-aligned TextViews, use wrap_content for natural text height;
            # center/bottom-aligned text keeps constrained height so gravity works.
            use_wrap_height = False
            if render_as == 'text':
                v_align = view_info['node'].get('style', {}).get(
                    'textAlignVertical', 'TOP')
                use_wrap_height = (v_align == 'TOP')

            attrs = [
                f'        android:id="@+id/{view_id}"',
                '        android:layout_width="0dp"',
                '        android:layout_height="wrap_content"' if use_wrap_height
                    else '        android:layout_height="0dp"',
            ]

            if view_info['x'] < 0:
                attrs.append(f'        android:translationX="{view_info["x"] / self.scale:g}dp"')
            if adj_y < 0:
                attrs.append(f'        android:translationY="{adj_y / self.scale:g}dp"')
            if view_info['opacity'] < 1.0:
                attrs.append(f'        android:alpha="{view_info["opacity"]:.6g}"')

            if render_as == 'text':
                attrs.extend(self._build_text_attrs(view_info['node']))
            elif render_as == 'image':
                attrs.extend(self._build_image_attrs(view_info))
            elif render_as == 'background':
                attrs.extend(self._build_background_attrs(view_info['node'], view_id,
                                                         view_info.get('background_crop_dp', 0)))

            shadows = [e for e in get_visible_effects(view_info['node'])
                       if e.get('type') == 'DROP_SHADOW']
            if shadows and not view_info.get('decorative_root_background'):
                offset_y = abs(shadows[0].get('offset', {}).get('y', 0))
                radius = shadows[0].get('radius', 0)
                elevation = max(offset_y, radius / 2) / self.scale
                if elevation >= 1:
                    attrs.append(f'        android:elevation="{int(round(elevation))}dp"')

            attrs.append(f'        app:layout_constraintWidth_percent="{w_pct:.6f}"')
            if not use_wrap_height:
                attrs.append(f'        app:layout_constraintHeight_percent="{h_pct:.6f}"')
            attrs.extend([
                f'        app:layout_constraintStart_toStartOf="@id/{v_guide}"',
                f'        app:layout_constraintTop_toTopOf="@id/{h_guide}"',
            ])

            view_xmls.append(f'    <{tag}\n' + '\n'.join(attrs) + ' />')

        lines = [
            '<?xml version="1.0" encoding="utf-8"?>',
            '<androidx.constraintlayout.widget.ConstraintLayout',
            '    xmlns:android="http://schemas.android.com/apk/res/android"',
            '    xmlns:app="http://schemas.android.com/apk/res-auto"',
            '    xmlns:tools="http://schemas.android.com/tools"',
            '    android:layout_width="match_parent"',
            '    android:layout_height="match_parent"',
        ]

        lines.append('    android:clipChildren="true"')
        if self.root.get('opacity', 1) < 1:
            lines.append(f'    android:alpha="{self.root["opacity"]:.6g}"')
        if not self.content_top:
            lines.extend(self._build_background_attrs(self.root, 'root'))

        lines.extend(['    >', ''])

        self._emit_guidelines(lines, 'vertical', self.v_guidelines)
        self._emit_guidelines(lines, 'horizontal', self.h_guidelines)

        lines.append('    <!-- Views -->')
        for vxml in view_xmls:
            lines.extend([vxml, ''])

        lines.append('</androidx.constraintlayout.widget.ConstraintLayout>')
        return '\n'.join(lines)


def main():
    parser = argparse.ArgumentParser(description='Convert Figma JSON to Android XML')
    parser.add_argument('input', help='Figma JSON data file')
    parser.add_argument('--node-id', help='Node ID to convert (auto-detected if single)')
    parser.add_argument('--output-dir', default='output')
    parser.add_argument('--base-width', type=int, default=360,
                        help='Target device width in dp (default: 360)')
    parser.add_argument('--include-statusbar', action='store_true',
                        help='Include Figma status bar mockup in layout (excluded by default)')
    parser.add_argument('--include-actionbar', action='store_true',
                        help='Include action bar / tab chrome in layout (excluded by default)')
    args = parser.parse_args()

    if args.base_width <= 0:
        print("Error: --base-width must be positive", file=sys.stderr)
        sys.exit(1)

    with open(args.input, 'r') as f:
        data = json.load(f)

    node_id = args.node_id
    if not node_id:
        node_ids = list(data.get('nodes', {}).keys())
        if len(node_ids) == 1:
            node_id = node_ids[0]
        else:
            print(f"Multiple nodes found: {node_ids}. Use --node-id.", file=sys.stderr)
            sys.exit(1)

    try:
        converter = FigmaToAndroidConverter(
            data, node_id, args.base_width,
            include_statusbar=args.include_statusbar,
            include_actionbar=args.include_actionbar,
        )
    except ValueError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    try:
        layout_xml, drawables = converter.convert()
    except ValueError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    print(f"Frame: {converter.root_w:.0f}x{converter.root_h:.0f}px "
          f"→ {converter.base_width_dp}x{converter.base_height_dp:.0f}dp "
          f"(scale: {converter.scale:.1f}x)")
    if converter.content_top > 0:
        chrome_dp = int(round(converter.content_top / converter.scale))
        print(f"Chrome excluded: top {converter.content_top:.0f}px ({chrome_dp}dp) "
              f"— content starts at y={converter.content_top:.0f}px")

    # Warn about small font sizes (< 12sp is below Android recommended minimum)
    small_texts = []
    for v in converter.collected_views:
        if v['render_as'] != 'text':
            continue
        style = v['node'].get('style', {})
        font_size_px = style.get('fontSize')
        if font_size_px is None:
            continue
        sp = round(font_size_px / converter.scale)
        if sp < 12:
            name = v['node'].get('name', '') or v['node'].get('characters', '')[:30]
            small_texts.append((name, sp, font_size_px))

    if small_texts:
        print(f"\nWarning: {len(small_texts)} text node(s) have fontSize < 12sp "
              f"(Android minimum recommended)")
        for name, sp, px in small_texts:
            print(f'  "{name}" → {sp}sp (from {px}px at {converter.scale:.1f}x scale)')
        print(f"Consider: Is the scale factor correct? "
              f"frame_width={converter.root_w:.0f} / {converter.base_width_dp}dp "
              f"= {converter.scale:.1f}x")

    layout_dir = os.path.join(args.output_dir, 'layout')
    os.makedirs(layout_dir, exist_ok=True)
    root_name = data['nodes'][node_id]['document'].get('name', 'screen')
    layout_path = os.path.join(layout_dir, f"layout_{sanitize_id(root_name)}.xml")
    with open(layout_path, 'w') as f:
        f.write(layout_xml)
    print(f"Layout: {layout_path}")

    # Write layout metadata for app integration and static preview sizing.
    meta = converter.build_layout_meta()
    meta_path = os.path.join(args.output_dir, 'layout_meta.json')
    with open(meta_path, 'w') as f:
        json.dump(meta, f, indent=2, ensure_ascii=False)
    print(f"Metadata: {meta_path}")

    if drawables:
        drawable_dir = os.path.join(args.output_dir, 'drawable')
        os.makedirs(drawable_dir, exist_ok=True)
        for name, content in drawables.items():
            path = os.path.join(drawable_dir, f"{name}.xml")
            with open(path, 'w') as f:
                f.write(content)
            print(f"Drawable: {path}")

    view_counts = {}
    for v in converter.collected_views:
        r = v['render_as']
        view_counts[r] = view_counts.get(r, 0) + 1

    print(f"\nViews: {len(converter.collected_views)} total")
    for kind, count in sorted(view_counts.items()):
        print(f"  {kind}: {count}")
    print(f"Guidelines: {len(converter.h_guidelines)} horizontal, "
          f"{len(converter.v_guidelines)} vertical")
    print(f"Drawables: {len(drawables)} shape resources")


if __name__ == '__main__':
    main()
