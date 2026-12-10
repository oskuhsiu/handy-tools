#!/usr/bin/env python3
"""Render an Android ConstraintLayout XML as a preview PNG."""

import os
import sys
import argparse
import math
import re
import json
from pathlib import Path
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


def _background(ref, size, drawables, scale, seen=(), colors=None):
    colors = colors or {}
    if ref and ref.startswith('@color/'):
        ref = colors.get(ref.removeprefix('@color/'),ref)
    def color(value):
        if value and value.startswith('@color/'):
            value = colors.get(value.removeprefix('@color/'))
        return parse_android_color(value)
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
                                              drawables, scale, seen+(name,), colors), (left, top))
        return layer
    solid, gradient, corners, stroke = [shape.find(tag) for tag in ('solid', 'gradient', 'corners', 'stroke')]
    if solid is not None:
        layer = Image.new('RGBA', size, color(_attr(solid, 'color')))
    if gradient is not None:
        start = color(_attr(gradient, 'startColor'))
        end = color(_attr(gradient, 'endColor'))
        middle = color(_attr(gradient, 'centerColor')) if _attr(gradient, 'centerColor') else None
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
            border = Image.new('RGBA', size, color(_attr(stroke, 'color')))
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
                  scale=2, drawable_dir=None, image_dirs=None, font_scale=1.0):
    """Render an Android ConstraintLayout XML to a PNG image."""
    # Avoid mutating caller's list
    if not math.isfinite(font_scale) or font_scale<=0:
        raise ValueError('font_scale must be finite and positive')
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
    resource_root = Path(xml_path).parent.parent
    values, colors, styles = {}, {}, {}
    for directory in (resource_root/'values', Path(xml_path).parent/'values'):
        if directory.is_dir():
            for path in directory.glob('*.xml'):
                for resource in ET.parse(path).getroot():
                    if resource.tag == 'string':
                        values[resource.get('name')] = resource
                    elif resource.tag == 'color':
                        colors[resource.get('name')] = resource.text
                    elif resource.tag == 'style':
                        styles[resource.get('name')] = {item.get('name'):item.text for item in resource}
    drawable_info = _load_drawable_info(drawable_dir)
    content = _background(_attr(cl_root, 'background'), (w, h), drawable_info, scale, colors=colors)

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

    font_cache, font_sources, limitations = {}, {}, set()
    view_bounds=[]

    def get_font(size_sp, reference=None):
        px = max(1, round(size_sp * scale * font_scale))
        key = (px, reference)
        if key not in font_cache:
            candidates = []
            if reference and reference.startswith('@font/'):
                name = reference.removeprefix('@font/')
                for directory in (resource_root/'font', Path(xml_path).parent/'font'):
                    family_xml = directory/(name+'.xml')
                    if family_xml.is_file():
                        variants = list(ET.parse(family_xml).getroot())
                        variants.sort(key=lambda item: (abs(_number(_attr(item, 'fontWeight'),400)-400), _attr(item, 'fontStyle') != 'normal'))
                        if variants:
                            selected = (_attr(variants[0], 'font') or '').removeprefix('@font/')
                            candidates.extend(str(directory/(selected+ext)) for ext in ('.ttf','.otf'))
                    candidates.extend(str(directory/(name+ext)) for ext in ('.ttf', '.otf'))
            candidates += FONT_PATHS
            for fp in candidates:
                try:
                    font_cache[key] = ImageFont.truetype(fp, px)
                    font_sources[str(key)] = fp
                    if reference and reference.startswith('@font/') and fp in FONT_PATHS:
                        limitations.add('Missing mapped preview font '+reference)
                    break
                except (OSError, IOError):
                    continue
            else:
                font_cache[key] = ImageFont.load_default()
                font_sources[str(key)] = 'Pillow bitmap fallback'
        return font_cache[key]

    def text_content(elem):
        raw = _attr(elem, 'text') or ''
        if raw.startswith('@string/'):
            resource = values.get(raw.removeprefix('@string/'))
            if resource is None:
                limitations.add('Missing string resource '+raw)
                return raw
            if len(resource):
                limitations.add('Styled string spans are approximate in Pillow; verify native style/baselines')
            raw = ''.join(resource.itertext())
        decoded=_decode_text(raw)
        return decoded.upper() if _attr(elem,'textAllCaps')=='true' else decoded

    def apply_style(elem):
        style_ref=elem.get('style')
        if style_ref:
            for key,value in styles.get(style_ref.removeprefix('@style/'),{}).items():
                prefix,name=key.split(':',1) if ':' in key else ('android',key)
                qname='{'+NS[prefix]+'}'+name
                if elem.get(qname) is None: elem.set(qname,value)

    def measure_element(elem, available_w, available_h, forced=None):
        """Basic LinearLayout measurement; no Android baseline/font equivalence."""
        apply_style(elem)
        tag=elem.tag.split('}')[-1]
        def dimension(axis, available):
            raw=_attr(elem,'layout_'+axis)
            if raw=='match_parent': return available
            if raw=='wrap_content': return None
            if raw and raw.endswith('dp'): return round(_number(raw)*scale)
            return None
        mw,mh=forced if forced else (dimension('width',available_w),dimension('height',available_h))
        if tag=='LinearLayout':
            padding=[round(_number(_attr(elem,'padding'+side))*scale) for side in ('Left','Top','Right','Bottom')]
            pl,pt,pr,pb=padding
            horizontal=_attr(elem,'orientation')=='horizontal'
            content_w=max(0,(mw if mw is not None else available_w)-pl-pr)
            content_h=max(0,(mh if mh is not None else available_h)-pt-pb)
            measured=[]
            for child in elem:
                cw,ch=measure_element(child,content_w,content_h)
                margins=[round(_number(_attr(child,'layout_margin'+side))*scale) for side in ('Left','Top','Right','Bottom')]
                measured.append([child,cw,ch,margins])
            natural_w=(sum(cw+m[0]+m[2] for _,cw,ch,m in measured) if horizontal else max((cw+m[0]+m[2] for _,cw,ch,m in measured),default=0))+pl+pr
            natural_h=(max((ch+m[1]+m[3] for _,cw,ch,m in measured),default=0) if horizontal else sum(ch+m[1]+m[3] for _,cw,ch,m in measured))+pt+pb
            return (max(1,round(natural_w if mw is None else mw)),max(1,round(natural_h if mh is None else mh)))
        if 'TextView' in tag or 'Button' in tag:
            font=get_font(_number(_attr(elem,'textSize'),DEFAULT_TEXT_SIZE_SP),_attr(elem,'fontFamily'))
            text=text_content(elem)
            natural=max((font.getlength(line) for line in text.split('\n')),default=0)
            if mw is None: mw=max(1,math.ceil(natural))
            lines=text.split('\n') if _attr(elem,'scrollHorizontally')=='true' else _wrap_text(text,font,max(1,mw))
            line_h=sum(font.getmetrics()) if hasattr(font,'getmetrics') else max(1,font.getbbox('Mg')[3])
            if _attr(elem,'lineHeight'): line_h=_number(_attr(elem,'lineHeight'))*scale*font_scale
            if mh is None: mh=round(len(lines)*line_h+max(0,len(lines)-1)*_number(_attr(elem,'lineSpacingExtra'))*scale)
        return max(0,round(mw or 0)),max(0,round(mh or 0))

    def render_element(elem, parent_w, parent_h, origin=(0, 0), frame_parent=False, forced_rect=None):
        style_ref = elem.get('style')
        if style_ref:
            for key,value in styles.get(style_ref.removeprefix('@style/'),{}).items():
                prefix,name = key.split(':',1) if ':' in key else ('android',key)
                qname = '{'+NS[prefix]+'}'+name
                if elem.get(qname) is None: elem.set(qname,value)
        tag = elem.tag.split('}')[-1]
        if _attr(elem,'autoSizeTextType')=='uniform':
            limitations.add('Native uniform AutoSize is not simulated: preview uses the configured maximum text size; fit, multilingual fallback and clipping require Android validation')
        if 'Guideline' in tag or 'Group' in tag:
            return
        layout_w, layout_h = _attr(elem, 'layout_width'), _attr(elem, 'layout_height')
        w_pct = _attr(elem, 'layout_constraintWidth_percent', ns='app')
        h_pct = _attr(elem, 'layout_constraintHeight_percent', ns='app')
        text = text_content(elem)
        font = get_font(_number(_attr(elem, 'textSize'), DEFAULT_TEXT_SIZE_SP), _attr(elem, 'fontFamily'))
        natural_width = max((font.getlength(line) for line in text.split('\n')), default=0)
        if layout_w == 'wrap_content':
            vw = measure_element(elem,parent_w,parent_h)[0] if tag=='LinearLayout' else max(1, math.ceil(natural_width))
        elif layout_w == 'match_parent':
            vw = parent_w
        elif w_pct is not None:
            vw = round(float(w_pct)*parent_w)
        elif layout_w and layout_w.endswith('dp'):
            vw = round(_number(layout_w)*scale)
        else:
            return
        if forced_rect: vw=forced_rect[2]
        nowrap = _attr(elem, 'scrollHorizontally') == 'true'
        lines = text.split('\n') if nowrap else _wrap_text(text, font, max(1, vw))
        if hasattr(font, 'getmetrics'):
            ascent, descent = font.getmetrics()
            line_height = ascent + descent
        else:
            bounds = font.getbbox('Mg')
            line_height = max(1, bounds[3]-bounds[1])
        if _attr(elem, 'lineHeight'):
            line_height = _number(_attr(elem, 'lineHeight'))*scale*font_scale
        spacing = _number(_attr(elem, 'lineSpacingExtra'))*scale
        text_height = round(len(lines)*line_height + max(0, len(lines)-1)*spacing)
        if layout_h == 'wrap_content':
            vh = measure_element(elem,parent_w,parent_h,(vw,None))[1] if tag=='LinearLayout' else max(1,text_height)
        elif layout_h == 'match_parent':
            vh = parent_h
        elif h_pct is not None:
            vh = round(float(h_pct)*parent_h)
        elif layout_h and layout_h.endswith('dp'):
            vh = round(_number(layout_h)*scale)
        else:
            vh = 20*scale
        if forced_rect: vh=forced_rect[3]
        if min(vw, vh) <= 0:
            return
        gravity = (_attr(elem, 'layout_gravity') or 'left|top').split('|')
        if forced_rect:
            vx,vy=forced_rect[:2]
        elif frame_parent:
            vx = (parent_w-vw)/2 if 'center_horizontal' in gravity else parent_w-vw if 'right' in gravity else 0
            vy = (parent_h-vh)/2 if 'center_vertical' in gravity else parent_h-vh if 'bottom' in gravity else 0
        else:
            start = _attr(elem, 'layout_constraintStart_toStartOf', ns='app')
            top = _attr(elem, 'layout_constraintTop_toTopOf', ns='app')
            if not start or not top:
                return
            vx = v_guidelines.get(start.removeprefix('@id/').removeprefix('@+id/'), 0)*parent_w
            vy = h_guidelines.get(top.removeprefix('@id/').removeprefix('@+id/'), 0)*parent_h
            end = _attr(elem, 'layout_constraintEnd_toEndOf', ns='app')
            if end:
                end_x = v_guidelines.get(end.removeprefix('@id/').removeprefix('@+id/'), 0)*parent_w
                bias = _number(_attr(elem, 'layout_constraintHorizontal_bias', ns='app'), .5)
                vx += (end_x-vx-vw)*bias
            bottom = _attr(elem, 'layout_constraintBottom_toBottomOf', ns='app')
            if bottom:
                bottom_y=h_guidelines.get(bottom.removeprefix('@id/').removeprefix('@+id/'),0)*parent_h
                bias=_number(_attr(elem,'layout_constraintVertical_bias',ns='app'),.5)
                vy+=(bottom_y-vy-vh)*bias
            if _attr(elem, 'layout_marginTop'):
                vy = _number(_attr(elem, 'layout_marginTop'))*scale
        vx = round(vx + origin[0] + _number(_attr(elem, 'translationX'))*scale)
        vy = round(vy + origin[1] + _number(_attr(elem, 'translationY'))*scale)
        view_bounds.append({'id':_attr(elem,'id'),'tag':tag,'x':vx,'y':vy,'width':vw,'height':vh,'text_line_count':len(lines) if 'TextView' in tag or 'Button' in tag else None})
        layer = _background(_attr(elem, 'background'), (vw, vh), drawable_info, scale, colors=colors)
        if 'ImageView' in tag:
            src = _attr(elem, 'src') or ''
            path = _find_image(src.removeprefix('@drawable/'), image_dirs)
            if path:
                with Image.open(path) as source:
                    source = source.convert('RGBA')
                    ratio = min(vw/source.width, vh/source.height)
                    size = (max(1, round(source.width*ratio)), max(1, round(source.height*ratio))) if (_attr(elem, 'scaleType') or 'fitCenter') == 'fitCenter' else (vw, vh)
                    source = source.resize(size, Image.Resampling.LANCZOS)
                    layer.alpha_composite(source, ((vw-size[0])//2, (vh-size[1])//2))
            else:
                layer.alpha_composite(Image.new('RGBA', (vw, vh), (220, 220, 220, 100)))
        if 'TextView' in tag or 'Button' in tag:
            draw = ImageDraw.Draw(layer)
            gravity = (_attr(elem, 'gravity') or 'left|top').split('|')
            ty = (vh-text_height)//2 if 'center_vertical' in gravity or 'center' in gravity else vh-text_height if 'bottom' in gravity else 0
            color_ref = _attr(elem, 'textColor') or ''
            color = parse_android_color(colors.get(color_ref.removeprefix('@color/'),color_ref)) or (0, 0, 0, 255)
            for line in lines:
                tw = font.getlength(line)
                tx = (vw-tw)/2 if 'center_horizontal' in gravity or 'center' in gravity else vw-tw if 'end' in gravity or 'right' in gravity else 0
                draw.text((tx, ty), line, fill=color, font=font)
                ty += line_height+spacing
        if tag in ('FrameLayout','LinearLayout'):
            # Render descendants onto a full-size temporary canvas so unclipped
            # auto-width children remain visible outside the source-size pivot box.
            temporary = Image.new('RGBA', content.size)
            temporary.alpha_composite(layer, (vx, vy))
            saved = content.copy()
            content.paste((0, 0, 0, 0), (0, 0, *content.size))
            if tag=='FrameLayout':
                for child in elem: render_element(child,vw,vh,(vx,vy),True)
            else:
                limitations.add('LinearLayout measurement/gravity is approximate; native validation required')
                pl,pt,pr,pb=[round(_number(_attr(elem,'padding'+side))*scale) for side in ('Left','Top','Right','Bottom')]
                cw,ch=max(0,vw-pl-pr),max(0,vh-pt-pb)
                horizontal=_attr(elem,'orientation')=='horizontal'
                children=[]; consumed=0; total_weight=0
                for child in elem:
                    cmw,cmh=measure_element(child,cw,ch)
                    margins=[round(_number(_attr(child,'layout_margin'+side))*scale) for side in ('Left','Top','Right','Bottom')]
                    weight=_number(_attr(child,'layout_weight'))
                    children.append([child,cmw,cmh,margins,weight])
                    consumed+=(cmw+margins[0]+margins[2]) if horizontal else (cmh+margins[1]+margins[3])
                    total_weight+=weight
                remaining=max(0,(cw if horizontal else ch)-consumed)
                if total_weight:
                    for entry in children:
                        child,cmw,cmh,margins,weight=entry
                        if not weight: continue
                        allocated=round(remaining*weight/total_weight)
                        if horizontal: cmw+=allocated
                        else: cmh+=allocated
                        # Height can change after a weighted text width is known.
                        if horizontal and _attr(child,'layout_height')=='wrap_content':
                            _,cmh=measure_element(child,cw,ch,(cmw,None))
                        entry[1],entry[2]=cmw,cmh
                    consumed=cw if horizontal else ch
                gravity=(_attr(elem,'gravity') or 'left|top').split('|')
                unused=max(0,(cw if horizontal else ch)-consumed)
                offset=unused/2 if ('center_horizontal' if horizontal else 'center_vertical') in gravity else unused if ('right' if horizontal else 'bottom') in gravity else 0
                cursor=offset
                for child,cmw,cmh,margins,weight in children:
                    left,top,right,bottom=margins
                    cross_available=(ch-top-bottom-cmh) if horizontal else (cw-left-right-cmw)
                    cross_gravity=(_attr(child,'layout_gravity') or '|'.join(gravity)).split('|')
                    cross=cross_available/2 if ('center_vertical' if horizontal else 'center_horizontal') in cross_gravity else cross_available if ('bottom' if horizontal else 'right') in cross_gravity else 0
                    cx=pl+cursor+left if horizontal else pl+left+cross
                    cy=pt+top+cross if horizontal else pt+cursor+top
                    render_element(child,cw,ch,(vx,vy),forced_rect=(cx,cy,cmw,cmh))
                    cursor+=(cmw+left+right) if horizontal else (cmh+top+bottom)

            if _attr(elem,'clipChildren')=='true':
                clipped=Image.new('RGBA',content.size)
                clipped.alpha_composite(content.crop((vx,vy,vx+vw,vy+vh)),(vx,vy))
                temporary.alpha_composite(clipped)
            else: temporary.alpha_composite(content)
            content.paste(saved)
            layer = temporary
            rotation = _number(_attr(elem, 'rotation'))
            if rotation:
                layer = layer.rotate(-rotation, resample=Image.Resampling.BICUBIC, center=(vx+vw/2, vy+vh/2))
            content.alpha_composite(_opacity(layer, float(_attr(elem, 'alpha') or 1)))
        else:
            rotation=_number(_attr(elem,'rotation'))
            if rotation:
                measured_width,measured_height=layer.size
                layer=layer.rotate(-rotation,resample=Image.Resampling.BICUBIC,expand=True)
                vx+=round((measured_width-layer.width)/2)
                vy+=round((measured_height-layer.height)/2)
            content.alpha_composite(_opacity(layer, float(_attr(elem, 'alpha') or 1)), (vx, vy))

    for elem in cl_root:
        render_element(elem, w, h)

    img.alpha_composite(_opacity(content, float(_attr(cl_root, 'alpha') or 1)))
    img.save(output_path)
    Path(str(output_path)+'.meta.json').write_text(json.dumps({'approximate': True,
        'renderer': 'Pillow; native Android validation required', 'font_sources': font_sources,
        'font_scale':font_scale,'view_bounds':view_bounds,
        'limitations': sorted(limitations)}, indent=2))
    print(f"Preview: {output_path} ({w}x{final_h}px)")
    return output_path


def main():
    parser = argparse.ArgumentParser(description='Render Android XML preview')
    parser.add_argument('xml_path', help='Path to layout XML file')
    parser.add_argument('-o', '--output', default='output/preview.png')
    parser.add_argument('--width', type=int, default=360)
    parser.add_argument('--height', type=int, default=800)
    parser.add_argument('--scale', type=int, default=2)
    parser.add_argument('--font-scale',type=float,default=1.0)
    parser.add_argument('--drawable-dir')
    parser.add_argument('--image-dir', action='append', default=[])
    args = parser.parse_args()

    render_layout(args.xml_path, args.output, args.width, args.height,
                  args.scale, args.drawable_dir, args.image_dir,args.font_scale)


if __name__ == '__main__':
    main()
