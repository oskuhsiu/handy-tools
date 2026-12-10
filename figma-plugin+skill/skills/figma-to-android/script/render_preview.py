#!/usr/bin/env python3
"""Render an Android ConstraintLayout XML as a preview PNG."""

import os
import sys
import argparse
import math
import re
import xml.etree.ElementTree as ET
from PIL import Image, ImageDraw, ImageFont, ImageChops

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from figma_utils import parse_android_color, parse_dp_value, DEFAULT_TEXT_SIZE_SP

NS = {
    'android': 'http://schemas.android.com/apk/res/android',
    'app': 'http://schemas.android.com/apk/res-auto',
}

FONT_PATHS = [
    '/System/Library/Fonts/Helvetica.ttc',          # macOS
    '/System/Library/Fonts/SFNSText.ttf',            # macOS
    '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf', # Linux
    'C:\\Windows\\Fonts\\arial.ttf',                  # Windows
]


def _attr(elem, name, ns='android'):
    return elem.get(f'{{{NS[ns]}}}{name}')


def _load_drawable_info(drawable_dir):
    info = {}
    if drawable_dir and os.path.isdir(drawable_dir):
        for fname in os.listdir(drawable_dir):
            if fname.endswith('.xml'):
                info[fname[:-4]] = ET.parse(os.path.join(drawable_dir, fname)).getroot()
    return info


def _number(value, default=0):
    return float(re.sub(r'(dp|sp|px)$', '', value)) if value else default


def _opacity(layer, alpha):
    layer.putalpha(layer.getchannel('A').point(lambda a: round(a * max(0, min(1, alpha)))))
    return layer


def _corner_mask(size, radii):
    w, h = size
    mask = Image.new('L', size, 255)
    for i, radius in enumerate(radii):
        r = min(round(radius), w // 2, h // 2)
        if r <= 0:
            continue
        x = 0 if i in (0, 3) else w-r
        y = 0 if i in (0, 1) else h-r
        circle = Image.new('L', (2*r, 2*r), 0)
        ImageDraw.Draw(circle).ellipse((0, 0, 2*r-1, 2*r-1), fill=255)
        cx = 0 if i in (0, 3) else r
        cy = 0 if i in (0, 1) else r
        mask.paste(circle.crop((cx, cy, cx+r, cy+r)), (x, y))
    return mask


def _background(ref, size, drawables, scale, seen=()):
    layer = Image.new('RGBA', size)
    if not ref:
        return layer
    if ref.startswith('#'):
        return Image.new('RGBA', size, parse_android_color(ref))
    name = ref.removeprefix('@drawable/')
    if name in seen or name not in drawables:
        return layer
    shape = drawables[name]
    w, h = size
    if shape.tag == 'inset':
        left, top, right, bottom = [round(_number(_attr(shape, 'inset'+side))*scale)
                                    for side in ('Left', 'Top', 'Right', 'Bottom')]
        expanded = (w-left-right, h-top-bottom)
        if min(expanded) > 0:
            layer.alpha_composite(_background(_attr(shape, 'drawable'), expanded,
                                              drawables, scale, seen+(name,)), (left, top))
        return layer
    solid, gradient, corners, stroke = [shape.find(tag) for tag in ('solid', 'gradient', 'corners', 'stroke')]
    if solid is not None:
        layer = Image.new('RGBA', size, parse_android_color(_attr(solid, 'color')))
    if gradient is not None:
        start = parse_android_color(_attr(gradient, 'startColor'))
        end = parse_android_color(_attr(gradient, 'endColor'))
        middle = parse_android_color(_attr(gradient, 'centerColor')) if _attr(gradient, 'centerColor') else None
        angle = math.radians(_number(_attr(gradient, 'angle')))
        dx, dy = math.cos(angle), -math.sin(angle)
        # Android's eight linear orientations run between bounding-box edges/corners.
        dx = 0 if abs(dx) < 1e-8 else math.copysign(1, dx)
        dy = 0 if abs(dy) < 1e-8 else math.copysign(1, dy)
        span = (dx*(w-1))**2 + (dy*(h-1))**2
        cx, cy = _number(_attr(gradient, 'centerX'), .5)*w, _number(_attr(gradient, 'centerY'), .5)*h
        radius = max(.001, _number(_attr(gradient, 'gradientRadius'), 1)*scale)
        pixels = []
        for y in range(h):
            for x in range(w):
                if _attr(gradient, 'type') == 'radial':
                    t = math.hypot(x-cx, y-cy)/radius
                else:
                    sx, sy = (0 if dx >= 0 else w-1), (0 if dy >= 0 else h-1)
                    t = ((x-sx)*dx*(w-1)+(y-sy)*dy*(h-1))/max(1, span)
                t = max(0, min(1, t))
                a, b = start, end
                if middle:
                    a, b, t = (start, middle, t*2) if t <= .5 else (middle, end, (t-.5)*2)
                pixels.append(tuple(round(av+(bv-av)*t) for av, bv in zip(a, b)))
        layer.putdata(pixels)
    base = _number(_attr(corners, 'radius')) if corners is not None else 0
    radii = [_number(_attr(corners, corner+'Radius'), base)*scale if corners is not None else 0
             for corner in ('topLeft', 'topRight', 'bottomRight', 'bottomLeft')]
    mask = _corner_mask(size, radii)
    layer.putalpha(ImageChops.multiply(layer.getchannel('A'), mask))
    if stroke is not None:
        sw = max(0, round(_number(_attr(stroke, 'width'))*scale))
        if sw:
            inner = Image.new('L', size)
            if w > 2*sw and h > 2*sw:
                inner.paste(_corner_mask((w-2*sw, h-2*sw), [max(0, r-sw) for r in radii]), (sw, sw))
            border = Image.new('RGBA', size, parse_android_color(_attr(stroke, 'color')))
            border.putalpha(ImageChops.multiply(border.getchannel('A'), ImageChops.subtract(mask, inner)))
            layer.alpha_composite(border)
    return layer


def _decode_text(text):
    # Decode Android escapes once, preserving non-ASCII and literal escaped slashes.
    escapes = {'n': '\n', 't': '\t', 'r': '\r'}
    return re.sub(r'\\(u[0-9a-fA-F]{4}|.)',
                  lambda m: chr(int(m[1][1:], 16)) if m[1].startswith('u') and len(m[1]) == 5
                  else escapes.get(m[1], m[1]), text)


def _wrap_text(text, font, width):
    lines = []
    for paragraph in text.split('\n'):
        line = ''
        for token in re.findall(r'\S+|[ \t]+', paragraph):
            if line and font.getlength(line+token) > width:
                lines.append(line.rstrip())
                line = ''
                if token.isspace():
                    continue
            for char in token.expandtabs(4):
                if line and font.getlength(line+char) > width:
                    lines.append(line)
                    line = ''
                line += char
        lines.append(line)
    return lines


def _find_image(drawable_name, image_dirs):
    """Find an actual image file for a drawable reference."""
    for img_dir in image_dirs:
        for ext in ('.png', '.jpg', '.webp'):
            path = os.path.join(img_dir, drawable_name + ext)
            try:
                if os.path.exists(path):
                    return path
            except OSError:
                pass
    return None


def render_layout(xml_path, output_path, canvas_width=360, canvas_height=800,
                  scale=2, drawable_dir=None, image_dirs=None):
    """Render an Android ConstraintLayout XML to a PNG image."""
    # Avoid mutating caller's list
    image_dirs = list(image_dirs or [])
    if drawable_dir:
        image_dirs.insert(0, drawable_dir)

    tree = ET.parse(xml_path)
    root = tree.getroot()

    # If root is a ScrollView, find the ConstraintLayout child
    root_tag = root.tag.split('}')[-1] if '}' in root.tag else root.tag
    cl_root = root
    if root_tag == 'ScrollView':
        for child in root:
            child_tag = child.tag.split('}')[-1] if '}' in child.tag else child.tag
            if 'ConstraintLayout' in child_tag:
                cl_root = child
                break

    w = canvas_width * scale

    # Use the ConstraintLayout's explicit dp height if specified, else canvas_height
    cl_height_str = _attr(cl_root, 'layout_height')
    if cl_height_str and cl_height_str.endswith('dp'):
        cl_height_dp = parse_dp_value(cl_height_str)
        h = cl_height_dp * scale
    else:
        h = canvas_height * scale


    # Create final canvas at device size; render ConstraintLayout onto it
    final_h = canvas_height * scale
    img = Image.new('RGBA', (w, final_h), 'white')
    drawable_info = _load_drawable_info(drawable_dir)
    content = _background(_attr(cl_root, 'background'), (w, h), drawable_info, scale)

    # Parse guidelines
    h_guidelines, v_guidelines = {}, {}
    for elem in cl_root:
        tag = elem.tag.split('}')[-1] if '}' in elem.tag else elem.tag
        if 'Guideline' not in tag:
            continue
        gid = (_attr(elem, 'id') or '').replace('@+id/', '').replace('@id/', '')
        orient = _attr(elem, 'orientation')
        pct = _attr(elem, 'layout_constraintGuide_percent', ns='app')
        if gid and pct:
            target = h_guidelines if orient == 'horizontal' else v_guidelines
            target[gid] = float(pct)

    # Font cache
    font_cache = {}

    def get_font(size_sp):
        px = max(1, int(size_sp * scale))
        if px not in font_cache:
            for fp in FONT_PATHS:
                try:
                    font_cache[px] = ImageFont.truetype(fp, px)
                    break
                except (OSError, IOError):
                    continue
            else:
                font_cache[px] = ImageFont.load_default()
        return font_cache[px]

    # Render views
    for elem in cl_root:
        tag = elem.tag.split('}')[-1] if '}' in elem.tag else elem.tag
        if 'Guideline' in tag or 'Group' in tag:
            continue

        w_pct = _attr(elem, 'layout_constraintWidth_percent', ns='app')
        start_ref = _attr(elem, 'layout_constraintStart_toStartOf', ns='app')
        top_ref = _attr(elem, 'layout_constraintTop_toTopOf', ns='app')

        if not all([w_pct, start_ref, top_ref]):
            continue

        start_id = start_ref.replace('@id/', '').replace('@+id/', '')

        vx = int(v_guidelines.get(start_id, 0) * w)
        vw = int(float(w_pct) * w)

        # Vertical position: dp margin from parent top, or guideline percentage
        margin_top_str = _attr(elem, 'layout_marginTop')
        if margin_top_str and margin_top_str.endswith('dp'):
            vy = parse_dp_value(margin_top_str) * scale
        else:
            top_id = top_ref.replace('@id/', '').replace('@+id/', '')
            vy = int(h_guidelines.get(top_id, 0) * h)
        # Negative design offsets are fixed dp translations, matching Android.
        vx += round(float((_attr(elem, 'translationX') or '0dp').removesuffix('dp')) * scale)
        vy += round(float((_attr(elem, 'translationY') or '0dp').removesuffix('dp')) * scale)


        # Height: percentage constraint, explicit dp, or wrap_content estimate.
        # "0dp" means match-constraint in ConstraintLayout — use percentage.
        layout_h = _attr(elem, 'layout_height')
        h_pct = _attr(elem, 'layout_constraintHeight_percent', ns='app')
        if h_pct and (layout_h == '0dp' or layout_h is None):
            vh = int(float(h_pct) * h)
        elif layout_h and layout_h.endswith('dp') and layout_h != '0dp':
            vh = parse_dp_value(layout_h) * scale
        elif layout_h == 'wrap_content':
            text_size = parse_dp_value(_attr(elem, 'textSize')) or DEFAULT_TEXT_SIZE_SP
            vh = int(text_size * scale * 1.3)
        else:
            vh = int(20 * scale)

        if vw <= 0 or vh <= 0:
            continue

        text = _decode_text(_attr(elem, 'text') or '')
        font = get_font(parse_dp_value(_attr(elem, 'textSize')) or DEFAULT_TEXT_SIZE_SP)
        lines = _wrap_text(text, font, vw)
        if hasattr(font, 'getmetrics'):
            ascent, descent = font.getmetrics()
            line_height = ascent + descent
        else:
            # Pillow's bitmap fallback has getbbox/getlength but no getmetrics.
            bounds = font.getbbox('Mg')
            line_height = max(1, bounds[3] - bounds[1])
        spacing = _number(_attr(elem, 'lineSpacingExtra')) * scale
        text_height = round(len(lines)*line_height + max(0, len(lines)-1)*spacing)
        if layout_h == 'wrap_content' and ('TextView' in tag or 'Button' in tag):
            vh = max(1, text_height)
        layer = _background(_attr(elem, 'background'), (vw, vh), drawable_info, scale)
        if 'ImageView' in tag:
            src = _attr(elem, 'src') or ''
            path = _find_image(src.removeprefix('@drawable/'), image_dirs)
            if path:
                with Image.open(path) as source:
                    source = source.convert('RGBA')
                    if (_attr(elem, 'scaleType') or 'fitCenter') == 'fitCenter':
                        ratio = min(vw/source.width, vh/source.height)
                        size = (max(1, round(source.width*ratio)), max(1, round(source.height*ratio)))
                    else:
                        size = (vw, vh)
                    source = source.resize(size, Image.Resampling.LANCZOS)
                    layer.alpha_composite(source, ((vw-size[0])//2, (vh-size[1])//2))
            else:
                layer.alpha_composite(Image.new('RGBA', (vw, vh), (220, 220, 220, 100)))
        if 'TextView' in tag or 'Button' in tag:
            text_layer = Image.new('RGBA', (vw, vh))
            draw = ImageDraw.Draw(text_layer)
            gravity = (_attr(elem, 'gravity') or 'start|top').split('|')
            ty = (vh-text_height)//2 if 'center_vertical' in gravity or 'center' in gravity else vh-text_height if 'bottom' in gravity else 0
            color = parse_android_color(_attr(elem, 'textColor')) or (0, 0, 0, 255)
            for line in lines:
                tw = font.getlength(line)
                tx = (vw-tw)/2 if 'center_horizontal' in gravity or 'center' in gravity else vw-tw if 'end' in gravity or 'right' in gravity else 0
                draw.text((tx, ty), line, fill=color, font=font)
                ty += line_height+spacing
            layer.alpha_composite(text_layer)
        content.alpha_composite(_opacity(layer, float(_attr(elem, 'alpha') or 1)), (vx, vy))

    img.alpha_composite(_opacity(content, float(_attr(cl_root, 'alpha') or 1)))
    img.save(output_path)
    print(f"Preview: {output_path} ({w}x{final_h}px)")
    return output_path


def main():
    parser = argparse.ArgumentParser(description='Render Android XML preview')
    parser.add_argument('xml_path', help='Path to layout XML file')
    parser.add_argument('-o', '--output', default='output/preview.png')
    parser.add_argument('--width', type=int, default=360)
    parser.add_argument('--height', type=int, default=800)
    parser.add_argument('--scale', type=int, default=2)
    parser.add_argument('--drawable-dir')
    parser.add_argument('--image-dir', action='append', default=[])
    args = parser.parse_args()

    render_layout(args.xml_path, args.output, args.width, args.height,
                  args.scale, args.drawable_dir, args.image_dir)


if __name__ == '__main__':
    main()
