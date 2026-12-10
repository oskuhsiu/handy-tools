#!/usr/bin/env python3
"""Convert Figma JSON data to Android ConstraintLayout XML + drawable resources."""

import os
import sys
import json
import argparse
import hashlib
import re
import math
import shutil
from pathlib import Path
from html import escape as escape_xml
from PIL import ImageFont

# Ensure figma_utils is importable regardless of CWD
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from auto_layout import is_auto_layout, plan_island, UnsupportedFlow
from layout_safety import LayoutSafety, select_component_map

from figma_utils import (
    sanitize_id, clean_node_id, node_to_drawable_name, escape_android_text,
    paint_color_to_hex, get_visible_fills, get_visible_strokes,
    get_visible_effects, classify_node, make_unique,
    is_status_bar_node, detect_action_bar_boundary, is_in_action_bar,
    CLASS_TEXT, CLASS_IMAGE, CLASS_IMAGE_GROUP,
    CLASS_BACKGROUND, CLASS_CONTAINER,
    DEFAULT_FONT_WEIGHT_BOLD_THRESHOLD, DEFAULT_TEXT_SIZE_SP,
    generate_gradient_xml, generate_solid_shape_xml,
    quarter_turn_geometry, validated_text_runs, parse_android_color,
)


class FigmaToAndroidConverter:
    def __init__(self, figma_data, node_id, base_width_dp=360,
                 include_statusbar=False, include_actionbar=False, font_map=None, component_map=None):
        self.figma_data = figma_data
        self.node_id = node_id
        self.include_statusbar = include_statusbar
        self.include_actionbar = include_actionbar

        node_data = figma_data.get('nodes', {}).get(node_id)
        if not node_data or 'document' not in node_data:
            raise ValueError(f"Node {node_id} not found or has no document")

        self.root = node_data['document']
        self._source_nodes = {}
        def index_source(node):
            self._source_nodes[node['id']] = node
            for child in node.get('children', []):
                index_source(child)
        index_source(self.root)
        self.auto_size = {}
        self.root_bounds = self.root.get('absoluteBoundingBox')
        if not self.root_bounds:
            raise ValueError(f"Root node has no absoluteBoundingBox")

        root_size = self.root.get('localSize') or self.root_bounds
        self.root_w = root_size.get('width', 0)
        self.root_h = root_size.get('height', 0)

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
        self.diagnostics = []
        self.fonts = {}
        self.font_families = {}
        self.font_manifest = []
        self.font_map_fallbacks = []
        self.text_render_overrides = []
        self.values = {}
        self._font_map = self._load_font_map(font_map)
        self.strings = {}
        self.colors = {}
        self.styles = {}
        self.resource_mapping = {}
        self.component_decisions = []
        self.token_decisions = []
        self._text_attrs_cache = {}
        self.auto_layout_decisions = []
        self._root_flow = False
        self.component_map_original = None
        self.component_map_provenance = None
        self.component_map = self._load_component_map(component_map)
        self.layout_safety = LayoutSafety(self.component_map.get('layoutSafety'), self.root,
                                          self._flow_details, self._layout_safety_excluded, self.scale)
        for parent_id in self.layout_safety.rows:
            try:
                plan = plan_island(self.layout_safety.virtual_nodes[parent_id], self.root, self._flow_details)
                if not plan or plan['kind'] != 'linear':
                    raise ValueError(f'Requested layoutSafety row {parent_id} conflicts with a replacement or raster plan')
            except UnsupportedFlow as exc:
                raise ValueError(f'Requested layoutSafety row {parent_id} is unsupported: {exc}') from exc


    def _load_component_map(self, config):
        """Explicit source identifiers and caller-owned Android integration decisions."""
        if config is None:
            return {}
        if isinstance(config, (str, os.PathLike)):
            config = json.loads(Path(config).read_text())
        config, self.component_map_original, self.component_map_provenance = select_component_map(config, self.node_id)
        fields = {'schemaVersion','viewIds','components','tokens','contentDescriptions','decorativeNodeIds','layoutSafety'}
        if not isinstance(config, dict) or set(config)-fields or type(config.get('schemaVersion',1)) is not int or config.get('schemaVersion',1) != 1:
            raise ValueError('Invalid component map: expected schemaVersion 1 and documented mapping fields')
        config = json.loads(json.dumps(config))
        aliases = config.get('viewIds', {})
        descriptions = config.get('contentDescriptions', {})
        decorative = config.get('decorativeNodeIds', [])
        tokens = config.get('tokens', {})
        rules = config.get('components', [])
        if not all(isinstance(v, dict) for v in (aliases, descriptions, tokens)) or not isinstance(decorative,list) or not isinstance(rules,list):
            raise ValueError('Component map viewIds/contentDescriptions/tokens must be objects; components/decorativeNodeIds must be arrays')
        if any(not isinstance(k,str) or not k or not re.fullmatch('[a-z][a-z0-9_]*',v) for k,v in aliases.items() if isinstance(v,str)) or any(not isinstance(v,str) for v in aliases.values()):
            raise ValueError('viewIds must contain valid Android resource aliases')
        if len(set(aliases.values())) != len(aliases):
            raise ValueError('viewIds aliases must be unique')
        if any(alias.startswith(('gl_h_','gl_v_','view_layout_safety_row_')) for alias in aliases.values()):
            raise ValueError('viewIds alias uses the reserved generated guideline namespace gl_h_ / gl_v_ or layout-safety row namespace')
        if any(nid.startswith('layout_safety_row_') for nid in aliases):
            raise ValueError('Generated layout-safety row identities cannot be assigned source aliases')
        if any(not isinstance(k,str) or not isinstance(v,str) or not v.strip() for k,v in descriptions.items()) or any(not isinstance(v,str) for v in decorative):
            raise ValueError('Accessibility node IDs/descriptions must be strings')
        if len(set(decorative)) != len(decorative) or set(decorative)&set(descriptions):
            raise ValueError('Conflicting or duplicate decorative node/description decisions')
        resource_names = {}
        for variable, token in tokens.items():
            if not isinstance(variable,str) or not isinstance(token,dict) or set(token)-{'resource','value'} or not isinstance(token.get('resource'),str) or not re.fullmatch('[a-z][a-z0-9_]*',token['resource']):
                raise ValueError('Token mappings require variable ID and a valid color resource name')
            value = token.get('value')
            if value is not None and (not isinstance(value,str) or not re.fullmatch('#(?:[0-9a-fA-F]{6}|[0-9a-fA-F]{8})',value)):
                raise ValueError('Token value must be #RRGGBB or #AARRGGBB')
            if token['resource'] in resource_names:
                raise ValueError('Token resource names must be unique')
            resource_names[token['resource']] = variable
        matches = set()
        reserved = {'android:id','android:layout_width','android:layout_height','android:layout_marginTop',
                    'android:translationX','android:translationY','android:rotation','android:elevation','android:translationZ','android:alpha'}
        platforms = {'Button','TextView','ImageView','View','CheckBox','RadioButton','EditText','Switch','ToggleButton','ProgressBar'}
        for rule in rules:
            if not isinstance(rule,dict) or set(rule)-{'match','androidClass','attributes','replaceSubtree'}:
                raise ValueError('Invalid component rule fields')
            match = rule.get('match')
            if not isinstance(match,dict) or len(match)!=1 or not set(match)<={'nodeId','componentKey','name'} or any(not isinstance(v,str) or not v for v in match.values()):
                raise ValueError('Component match requires exactly one non-empty nodeId, componentKey or exact name')
            match_key = tuple(match.items())
            if match_key in matches:
                raise ValueError('Duplicate component match rule')
            matches.add(match_key)
            klass = rule.get('androidClass','')
            if not isinstance(klass,str) or (klass not in platforms and not re.fullmatch(r'(?:[A-Za-z_]\w*\.)+[A-Za-z_]\w*',klass)):
                raise ValueError('androidClass must be a supported platform class or qualified Java class')
            if rule.get('replaceSubtree',True) is not True:
                raise ValueError('Component replacement requires replaceSubtree:true')
            attrs = rule.get('attributes',{})
            if not isinstance(attrs,dict) or any(not isinstance(k,str) or not re.fullmatch(r'(android|app):[A-Za-z_]\w*',k) or not isinstance(v,(str,int,float,bool)) or (isinstance(v,float) and not math.isfinite(v)) for k,v in attrs.items()):
                raise ValueError('Component attributes must be scalar android:/app: XML attributes')
            if set(attrs)&reserved or any(k.startswith('app:layout_constraint') or k.startswith('android:layout_') for k in attrs):
                raise ValueError('Component attributes cannot override geometry, IDs, alpha or Z order')
            simple = klass.removeprefix('android.widget.').removeprefix('android.view.')
            if simple in platforms:
                text_class = simple in {'Button','TextView','CheckBox','RadioButton','EditText','Switch','ToggleButton'}
                if (not text_class and any(k.startswith('android:text') for k in attrs)) or (simple != 'ImageView' and 'android:src' in attrs):
                    raise ValueError(f'Incompatible attributes for {klass}')
            if attrs.get('android:importantForAccessibility') == 'no' and 'android:contentDescription' in attrs:
                raise ValueError('Component cannot be decorative and have a content description')
        all_nodes = []
        def collect(node):
            all_nodes.append(node)
            for child in node.get('children',[]): collect(child)
        collect(self.root)
        for node in all_nodes:
            matched = [r for r in rules if self._rule_matches(r,node)]
            if len(matched)>1:
                raise ValueError(f"Node {node['id']}: conflicting component rules")
            if matched and node is self.root:
                raise ValueError('Replacing the root viewport is unsupported; map a child component')
            rule_attrs = matched[0].get('attributes',{}) if matched else {}
            if (node['id'] in descriptions and 'android:contentDescription' in rule_attrs) or (node['id'] in decorative and ('android:contentDescription' in rule_attrs or rule_attrs.get('android:importantForAccessibility')=='yes')):
                raise ValueError(f"Node {node['id']}: conflicting accessibility rules")
        defaults = {self._default_view_id(node,kind) for node in all_nodes for kind in ('text','image','background') if node['id'] not in aliases}
        if defaults & set(aliases.values()):
            raise ValueError('Explicit view alias collides with a generated node ID')
        for rule in rules:
            if not any(self._rule_matches(rule,node) for node in all_nodes):
                self._diagnose(self.root,'unmatched-component-rule',f'No source node matches {rule["match"]}')
        for nid in set(aliases)|set(descriptions)|set(decorative):
            if not any(node['id']==nid for node in all_nodes):
                self._diagnose({'id':nid},'unmatched-node-mapping','Explicit mapping has no source node in this frame')
        return config

    def _component_key(self, node):
        return node.get('componentKey') or self.figma_data.get('components',{}).get(node.get('componentId'),{}).get('key')

    def _layout_safety_excluded(self, chain):
        status_context = False
        for node in chain:
            if not node.get('visible', True):
                return True
            if node is self.root:
                continue
            status_context = status_context or is_status_bar_node(node)
            if not self.include_statusbar and status_context:
                return True
            if (not self.include_actionbar and not status_context
                    and is_in_action_bar(node, self.root_bounds, self.chrome_bottom)):
                return True
        return False

    def _rule_matches(self, rule, node):
        field, value = next(iter(rule['match'].items()))
        actual = {'nodeId':node.get('id'),'name':node.get('name'),'componentKey':self._component_key(node)}[field]
        return actual == value

    def _default_view_id(self, node, render_as):
        return {'text':'tv','image':'iv'}.get(render_as,'view')+'_'+clean_node_id(node['id'])

    def _color_reference(self, node, paint, property_name='fills'):
        color = paint_color_to_hex(paint)
        binding = paint.get('boundVariables',{}).get('color')
        if not binding:
            bindings = node.get('boundVariables',{}).get(property_name)
            paints = node.get(property_name,[])
            if isinstance(bindings,list) and paint in paints and paints.index(paint)<len(bindings):
                binding = bindings[paints.index(paint)]
            elif isinstance(bindings,dict) and 'id' in bindings:
                binding = bindings
        variable = binding.get('id') if isinstance(binding,dict) else None
        token = self.component_map.get('tokens',{}).get(variable)
        if token:
            base_color = token.get('value') or paint_color_to_hex({**paint,'opacity':1})
            rgba = parse_android_color(base_color)
            opacity = paint.get('opacity',1)
            color = paint_color_to_hex({'color':dict(zip(('r','g','b','a'),(v/255 for v in rgba))), 'opacity':opacity})
            self._register_color(token['resource'],base_color.upper())
            resource = token['resource'] if opacity==1 else token['resource']+'_alpha_'+hashlib.sha256(color.encode()).hexdigest()[:8]
            self._register_color(resource,color)
            decision = {'node_id':node['id'],'variable_id':variable,'resource':resource,'value':color,'source':'configured' if token.get('value') else 'resolved-paint'}
            if decision not in self.token_decisions: self.token_decisions.append(decision)
            return '@color/'+resource
        if variable:
            self._diagnose(node,'unmapped-color-token',f'No explicit token mapping for {variable}; retain resolved source paint')
        resource = 'figma_color_'+color.lstrip('#').lower()
        self._register_color(resource,color)
        return '@color/'+resource

    def _register_color(self, name, value):
        if name in self.colors and self.colors[name] != value:
            raise ValueError(f'Color resource {name} resolves to conflicting paint values; configure one explicit token value')
        self.colors[name] = value

    def _string_reference(self, node, text=None, prefix='text'):
        name = prefix+'_'+clean_node_id(node['id'])
        text = node.get('characters','') if text is None else text
        self.strings[name] = escape_android_text(text)
        return '@string/'+name

    def _accessibility_attrs(self, view):
        node = view['node']; nid = node['id']
        descriptions = self.component_map.get('contentDescriptions',{})
        attrs = []
        semantic = None
        if nid in self.component_map.get('decorativeNodeIds',[]):
            attrs += ['        android:importantForAccessibility="no"', '        android:contentDescription="@null"']
            decision = {'status':'decorative','source':'explicit-map'}
        else:
            semantic = descriptions.get(nid, view.get('semantic_label'))
            if semantic is not None:
                attrs.append(f'        android:contentDescription="{self._string_reference(node,semantic,"description")}"')
                attrs.append('        android:importantForAccessibility="yes"')
                decision = {'status':'labeled','source':'explicit-map' if nid in descriptions else 'source-text','text':semantic}
            elif view['render_as']=='image':
                self._diagnose(node,'unresolved-image-accessibility','Image semantics unresolved: configure contentDescriptions or decorativeNodeIds; no label inferred from layer name')
                decision = {'status':'unresolved','source':None}
            else:
                component_text=view.get('component_rule',{}).get('attributes',{}).get('android:text')
                decision = {'status':'native-text' if view['render_as']=='text' or component_text is not None else 'unspecified','source':'source-text' if view['render_as']=='text' else 'explicit-component-attributes' if component_text is not None else None}
        if nid in self.resource_mapping:
            self.resource_mapping[nid]['accessibility'] = decision
        return attrs

    def _component_attrs(self, view):
        node = view['node']; rule=view['component_rule']; attrs=[]
        for key,value in rule.get('attributes',{}).items():
            if isinstance(value,bool): value='true' if value else 'false'
            else: value=str(value)
            reference = bool(re.fullmatch(r'@(?:[a-zA-Z_][\w.]*:)?[a-zA-Z_][\w.]*/[a-zA-Z_][\w.]*|@null|\?(?:[a-zA-Z_][\w.]*:)?attr/[a-zA-Z_][\w.]*',value))
            if key in ('android:text','android:contentDescription') and not reference:
                value=self._string_reference(node,value,'text' if key=='android:text' else 'description')
            attrs.append(f'        {key}="{escape_xml(value,quote=True)}"')
            if value.startswith(('@','?')) and not value.startswith(('@string/text_','@string/description_','@null')):
                self._diagnose(node,'explicit-external-resource',f'Caller must provide configured resource {value}')
        if any(rule.get('attributes',{}).get(key) in (True,'true') for key in ('android:clickable','android:checkable')):
            self._diagnose(node,'host-behavior-unverified','Configured interactive/state attributes require host behavior; no click handlers or navigation are generated')
        return attrs

    def _finalize_values(self):
        if self.strings:
            self.values['strings.xml'] = '<?xml version="1.0" encoding="utf-8"?>\n<resources>\n'+ '\n'.join(f'    <string name="{name}" formatted="false">{value}</string>' for name,value in sorted(self.strings.items()))+'\n</resources>'
        if self.colors:
            self.values['colors.xml'] = '<?xml version="1.0" encoding="utf-8"?>\n<resources>\n'+ '\n'.join(f'    <color name="{name}">{value}</color>' for name,value in sorted(self.colors.items()))+'\n</resources>'
        if self.styles:
            self.values['styles.xml'] = '<?xml version="1.0" encoding="utf-8"?>\n<resources>\n'+ '\n'.join(f'    <style name="{name}">\n'+ '\n'.join(f'        <item name="{key}">{value}</item>' for key,value in items)+'\n    </style>' for name,items in sorted(self.styles.items()))+'\n</resources>'

    def _prepare_text_styles(self):
        groups = {}
        text_views=[]
        def collect(plan):
            if plan['kind']=='text': text_views.append({'node':plan['node'],'render_as':'text'})
            for child in plan.get('children',[]): collect(child)
        for view in self.collected_views:
            if view['render_as']=='text': text_views.append(view)
            elif view['render_as']=='linear': collect(view['flow_plan'])
        for view in text_views:
            attrs=self._build_text_attrs(view['node'])
            self._text_attrs_cache[view['node']['id']]=attrs
            # Keep fit configuration explicit on each TextView, even when its
            # ordinary typography shares a style resource with another node.
            shared=tuple(attr for attr in attrs if not attr.strip().startswith(
                ('android:text=', 'android:autoSize', 'android:maxLines=')))
            groups.setdefault(shared,[]).append(view['node']['id'])
        for attrs,nids in groups.items():
            if len(nids)<2: continue
            name='FigmaText_'+hashlib.sha256('\n'.join(attrs).encode()).hexdigest()[:16]
            items=[]
            for attr in attrs:
                key,value=attr.strip().split('=',1)
                items.append((key,value[1:-1]))
            self.styles[name]=items
            for nid in nids:
                own=[attr for attr in self._text_attrs_cache[nid] if attr not in attrs]
                self._text_attrs_cache[nid]=own+[f'        style="@style/{name}"']

    def _text_attributes(self,node):
        return self._text_attrs_cache.get(node['id']) or self._build_text_attrs(node)

    def _load_font_map(self, font_map):
        if font_map is None:
            return {}
        base = Path.cwd()
        if isinstance(font_map, (str, os.PathLike)):
            path = Path(font_map).resolve()
            base = path.parent
            font_map = json.loads(path.read_text())
        if not isinstance(font_map, dict) or set(font_map) != {'fonts'} or not isinstance(font_map['fonts'], list):
            raise ValueError('Font map must contain {"fonts": [{"family", "style", "path", "resource"?}]}')
        mapping, resources = {}, {}
        for entry in font_map['fonts']:
            if not isinstance(entry, dict) or not {'family', 'style', 'path'} <= set(entry) or set(entry)-{'family','style','path','resource'}:
                raise ValueError('Invalid font map entry: expected family, style, path and optional resource')
            if any(not isinstance(entry.get(k), str) or not entry[k] for k in ('family','style','path')) or ('resource' in entry and not isinstance(entry['resource'],str)):
                raise ValueError('Font map family, style, path and resource must be non-empty strings')
            path = (base / entry['path']).absolute()
            digest, error = None, None
            try:
                if not path.is_file() or path.suffix.lower() not in ('.ttf','.otf'):
                    raise ValueError('file is missing or is not a TTF/OTF file')
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                ImageFont.truetype(str(path),16)
            except (OSError,ValueError,ImportError) as exc:
                error = str(exc)
            identity = digest or hashlib.sha256(str(path).encode()).hexdigest()
            resource = entry.get('resource') or ('font_' + sanitize_id(entry['family']+'_'+entry['style']).lstrip('_') + '_' + identity[:12])
            if not re.fullmatch('[a-z][a-z0-9_]*', resource):
                raise ValueError(f'Invalid Android font resource name: {resource}')
            key = (entry['family'], entry['style'])
            if key in mapping or (resource in resources and (digest is None or resources[resource] != digest)):
                raise ValueError(f'Duplicate/conflicting font mapping: {key} / {resource}')
            mapping[key] = {'family': key[0], 'style': key[1], 'path': str(path),
                            'resource': resource, 'sha256': digest,'available':error is None}
            if error:
                mapping[key]['fallback_reason']=error
                self.font_map_fallbacks.append({**mapping[key],'native_fallback':'sans-serif'})
                self._diagnose({'id':None},'font-map-fallback',f'{key[0]} / {key[1]}: {path}: {error}; conversion continues with native sans-serif fallback')
            resources[resource] = digest
        return mapping

    def _font_for(self, node):
        style = node.get('style', {})
        key = (style.get('fontFamily', ''), style.get('fontStyle', 'Regular'))
        mapped = self._font_map.get(key)
        if mapped and not mapped.get('available',True):
            self._diagnose(node,'font-fallback',f'Mapped font unavailable for {key[0]} / {key[1]}: {mapped.get("fallback_reason")}; retain native text with Android sans-serif metrics UNVERIFIED')
            return None
        runs = node.get('textRuns') or []
        styles = [style]+[r.get('style', {}) for r in runs]
        variants = {(s.get('fontFamily', ''), s.get('fontStyle', 'Regular')):s for s in styles}
        if mapped and len(variants) > 1:
            if any(variant not in self._font_map or not self._font_map[variant].get('available',True) for variant in variants):
                self._diagnose(node, 'mixed-font-fallback', 'A mixed text style has no explicit mapped font file; use Android sans-serif for the entire node rather than synthesize a mapped font weight.')
                return None
            if len({family for family, _ in variants}) > 1:
                self._diagnose(node,'native-text-approximation','Mixed font families use native sans-serif; per-run family metrics are approximated while editable text and supported spans are retained')
                return None
            entries = []
            for variant, run_style in sorted(variants.items()):
                entry = self._font_map[variant]
                self.fonts[entry['resource']] = entry['path']
                if entry not in self.font_manifest:
                    self.font_manifest.append(entry)
                italic = any(s in variant[1].lower() for s in ('italic', 'oblique'))
                entries.append((entry['resource'], int(run_style.get('fontWeight',400)), 'italic' if italic else 'normal'))
            signatures={}
            for resource,weight,mode in entries:
                if (weight,mode) in signatures and signatures[weight,mode]!=resource:
                    self._diagnose(node,'native-text-approximation','Mixed mapped font variants share a weight/style; use native sans-serif with supported spans instead of rasterizing editable text')
                    return None
                signatures[weight,mode]=resource
            signature = json.dumps(entries, separators=(',',':'))
            family_resource = 'family_'+hashlib.sha256(signature.encode()).hexdigest()[:16]
            self.font_families[family_resource] = ('<?xml version="1.0" encoding="utf-8"?>\n'
                '<font-family xmlns:android="http://schemas.android.com/apk/res/android">\n'+
                '\n'.join(f'    <font android:font="@font/{resource}" android:fontWeight="{weight}" android:fontStyle="{mode}" />' for resource,weight,mode in entries)+
                '\n</font-family>')
            return {**mapped, 'resource': family_resource, 'mixed_family':True}
        if mapped:
            self.fonts[mapped['resource']] = mapped['path']
            if mapped not in self.font_manifest:
                self.font_manifest.append(mapped)
            return mapped
        self._diagnose(node, 'font-fallback', f'No explicit font mapping for {key[0] or "unknown family"} / {key[1]}; Android sans-serif fallback metrics are UNVERIFIED.')
        return None

    def _diagnose(self, node, code, message):
        diagnostic = {'node_id': node.get('id'), 'code': code, 'message': message}
        if diagnostic not in self.diagnostics:
            self.diagnostics.append(diagnostic)

    def write_resources(self, output_dir):
        """Write auxiliary resources; convert() retains its original two-item API."""
        root = Path(output_dir)
        for name, xml in self.values.items():
            (root/'values').mkdir(parents=True, exist_ok=True)
            (root/'values'/name).write_text(xml)
        for resource, xml in self.font_families.items():
            (root/'font').mkdir(parents=True, exist_ok=True)
            (root/'font'/(resource+'.xml')).write_text(xml)
        for resource, source in self.fonts.items():
            (root/'font').mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, root/'font'/(resource+Path(source).suffix.lower()))
        (root/'font_manifest.json').write_text(json.dumps({'minimum_android_api': 26 if self.fonts else None,
            'fonts': self.font_manifest, 'fallbacks':self.font_map_fallbacks, 'diagnostics': self.diagnostics}, indent=2, ensure_ascii=False))

    def convert(self):
        """Main entry point. Returns (layout_xml, drawables_dict)."""
        if self.content_top and get_visible_fills(self.root):
            self.collected_views.append({'node': self.root, 'x': 0, 'y': self.content_top,
                'width': self.root_w, 'height': self.effective_h, 'opacity': 1,
                'render_as': 'background', 'background_crop_dp': self.content_top / self.scale})
        self._walk_tree(self.root, depth=0)
        layout=self._generate_layout_xml()
        self._finalize_values()
        return layout, self.drawables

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
            'resource_mapping': self.resource_mapping,
            'component_mapping': {'schema_version':self.component_map.get('schemaVersion',1), 'sha256':hashlib.sha256(json.dumps(self.component_map,sort_keys=True,separators=(',',':')).encode()).hexdigest(), 'components':self.component_decisions, 'tokens':self.token_decisions} if self.component_map else None,
            'layout_resource': 'layout_'+clean_node_id(self.node_id),
            'auto_layout': self.auto_layout_decisions,
            'diagnostics': self.diagnostics,
            'native_font_resources_min_api': 26 if self.fonts else None,
            'font_resources': self.font_manifest,
            'auto_size': self.auto_size,
            'native_auto_size_min_api': 26,
            'fallback_line_spacing_min_api': 28,
            'font_map_fallbacks':self.font_map_fallbacks,
            'text_render_overrides':self.text_render_overrides,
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

        if self.component_map_provenance is not None:
            meta['component_map_provenance'] = self.component_map_provenance
        if self.layout_safety.requested is not None:
            meta['layout_safety'] = {'requested': self.layout_safety.requested,
                                     'actual': self.layout_safety.actual}
        return meta

    def _recurse_children(self, node, depth, ancestor_alpha=1, status_context=False, flow_blocked=False):
        """Recurse into children — single recursion point."""
        effective = self.layout_safety.virtual_nodes.get(node['id'], node)
        for child in effective.get('children', []):
            self._walk_tree(child, depth + 1, ancestor_alpha, status_context, flow_blocked)

    def _walk_tree(self, node, depth=0, ancestor_alpha=1, status_context=False, flow_blocked=False):
        """Walk the Figma tree with intelligent classification."""
        if not node.get('visible', True):
            return
        if node.get('type')=='TEXT':
            validated_text_runs(node)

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

        if node['id'] in self.layout_safety.rows:
            self._collect_flow_island(node, ancestor_alpha, explicit_repair=True)
            return

        if is_auto_layout(node) and not flow_blocked and not any(self._rule_matches(rule,node) for rule in self.component_map.get('components',[])):
            if self._collect_flow_island(node, ancestor_alpha, depth==0):
                return
            flow_blocked=True

        if depth == 0:
            self._recurse_children(node, depth, 1, status_context, flow_blocked)
            return

        component_rule = next((rule for rule in self.component_map.get('components',[]) if self._rule_matches(rule,node)),None)
        if component_rule:
            bounds = node.get('absoluteBoundingBox')
            if not bounds or min(bounds.get('width',0),bounds.get('height',0))<=0:
                raise ValueError(f"Node {node['id']}: mapped component has no usable bounds")
            view = {'node':node,'x':bounds['x']-self.root_bounds['x'],'y':bounds['y']-self.root_bounds['y'],
                    'width':bounds['width'],'height':bounds['height'],'opacity':combined_alpha,
                    'render_as':'component','component_rule':component_rule}
            if self.root.get('absoluteTransform') and node.get('absoluteTransform') and node.get('localSize'):
                try: view.update(quarter_turn_geometry(self.root['absoluteTransform'],node['absoluteTransform'],node['localSize']))
                except ValueError as exc: raise ValueError(f"Node {node['id']}: component replacement {exc}") from exc
            self.collected_views.append(view)
            self.component_decisions.append({'node_id':node['id'],'match':component_rule['match'],'android_class':component_rule['androidClass'],'replace_subtree':True,'source_component_key':self._component_key(node)})
            return

        plan = self._effective_export_plan(node)
        cls = classify_node(node)
        asset = None
        if plan:
            mode = plan['renderMode']
            if mode == 'skip':
                return
            cls = CLASS_IMAGE if mode == 'raster' else plan['classification']
            if mode == 'raster':
                asset = self.figma_data.get('_assetManifest', {}).get(plan['assetRef'])
                if not asset:
                    raise ValueError(f"Node {node['id']}: raster plan has no asset manifest entry")
                self._diagnose(node, 'raster-fallback', plan.get('reason', 'Producer selected raster rendering'))
        bounds = (asset.get('renderBounds') if asset else None) or (node.get('absoluteRenderBounds') if cls in (CLASS_IMAGE, CLASS_IMAGE_GROUP) else None) or node.get('absoluteBoundingBox')
        if not bounds:
            self._recurse_children(node, depth, combined_alpha, status_context, flow_blocked)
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

        # Zero-size text can still contain editable spaces/empty copy and native
        # auto-sizing can measure it. Keep its source geometry; never pad it.
        if (bw <= 0 or bh <= 0) and cls != CLASS_TEXT:
            self._recurse_children(node, depth, combined_alpha, status_context, flow_blocked)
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
            validated_text_runs(node)
            if self.root.get('absoluteTransform') and node.get('absoluteTransform') and node.get('localSize'):
                try:
                    view_base.update(quarter_turn_geometry(self.root['absoluteTransform'], node['absoluteTransform'], node['localSize']))
                except ValueError as exc:
                    raise ValueError(f"Node {node['id']}: {exc}") from exc
            else:
                self._diagnose(node, 'legacy-text-geometry', 'Missing localSize/absoluteTransform; preserve legacy AABB geometry without inferring rotation.')
            if not node.get('textAutoResize', node.get('style', {}).get('textAutoResize')):
                self._diagnose(node, 'legacy-text-sizing', 'Missing textAutoResize; preserve legacy sizing without inferring auto-width.')
            self.collected_views.append({**view_base, 'render_as': 'text'})

        elif cls in (CLASS_IMAGE, CLASS_IMAGE_GROUP):
            self.collected_views.append({
                **view_base,
                'render_as': 'image',
                'drawable_name': asset['drawableName'] if asset else node_to_drawable_name(node),
                'semantic_label': (plan or {}).get('semanticLabel', node.get('characters') if node.get('type') == 'TEXT' else None),
            })

        elif cls == CLASS_BACKGROUND:
            if get_visible_fills(node) or get_visible_strokes(node):
                self.collected_views.append({**view_base, 'render_as': 'background'})

        elif cls == CLASS_CONTAINER:
            if get_visible_fills(node) or get_visible_strokes(node):
                self.collected_views.append({**view_base, 'render_as': 'background'})
            self._recurse_children(node, depth, combined_alpha, status_context, flow_blocked)

    def _effective_export_plan(self,node):
        """Prefer editable text over known automatic style rasters; never mutate source."""
        raw=self.figma_data.get('_exportPlan',{}).get(node.get('id'))
        if not raw or node.get('type')!='TEXT' or raw.get('renderMode')!='raster': return raw
        # Explicit missing-font image opt-in and geometry fallbacks retain their
        # authoritative producer decisions, even if the node also has rich styles.
        if self.figma_data.get('_exportOptions',{}).get('rasterizeMissingFonts') is True and node.get('hasMissingFont'):
            return raw
        if raw.get('decisionSource')=='explicit-static-option': return raw
        legacy={
            'unsupported-text-runs: '+reason for reason in ('mixed-font-family','mixed-font-size','mixed-letter-spacing','mixed-line-height','mixed-font-weight','mixed-font-style')}
        legacy.update('unsupported-text-style: '+reason for reason in ('text-decoration','text-case','list','paragraph-spacing-or-indent','open-type-features','fill'))
        coded=raw.get('reasonCode')=='text-style-approximation' and raw.get('decisionSource')=='automatic-style-approximation'
        compatible=not raw.get('reasonCode') and not raw.get('decisionSource') and raw.get('reason') in legacy
        if not (coded or compatible): return raw
        decision={'node_id':node['id'],'source_plan':dict(raw),'effective_render_mode':'native',
                  'policy':'editable-text-preferred','approximation':raw.get('reason','text-style-approximation')}
        if decision not in self.text_render_overrides: self.text_render_overrides.append(decision)
        self._diagnose(node,'native-text-plan-override',f'Automatic style raster overridden to preserve editable native text: {decision["approximation"]}; source plan/PNG retained unchanged')
        return {**raw,'classification':CLASS_TEXT,'renderMode':'native'}

    def _diagnose_text_style(self,node):
        styles=[node.get('style',{})]+[run.get('style',{}) for run in node.get('textRuns',[])]
        unsupported=[]
        source_plan=self.figma_data.get('_exportPlan',{}).get(node.get('id'),{})
        if source_plan.get('reasonCode')=='text-style-approximation':
            self._diagnose(node,'native-text-approximation','Producer native style approximation: '+source_plan.get('reason','unsupported text style')+'; editable characters/runs retained')
        paints=[paint for paint in node.get('fills',[]) if paint.get('visible',True)]
        if len(paints)>1 or any(paint.get('type')!='SOLID' for paint in paints):
            unsupported.append('text paint; first visible solid or default text color used')
        for style in styles:
            if any(style.get(k) for k in ('paragraphIndent','paragraphSpacing','indentation','listSpacing')):
                unsupported.append('paragraph spacing/indent; original characters and newlines retained')
            if style.get('textDecoration') not in (None,'NONE'): unsupported.append('text decoration')
            if style.get('textCase') not in (None,'ORIGINAL','UPPER'): unsupported.append('text case '+str(style['textCase']))
            if style.get('listOptions',{}).get('type') not in (None,'NONE'): unsupported.append('list formatting')
            if style.get('openTypeFeatures'): unsupported.append('OpenType features')
        if node.get('hasMissingFont'):
            self._diagnose(node,'missing-source-font','Figma reports a missing source font; retain editable native text using the mapped or declared Android fallback font; metrics remain UNVERIFIED')
        for feature in sorted(set(unsupported)):
            self._diagnose(node,'native-text-approximation',f'Native approximation for {feature}; no automatic style rasterization')

    def _flow_details(self,node):
        if node.get('type')=='TEXT': validated_text_runs(node)
        rule=next((r for r in self.component_map.get('components',[]) if self._rule_matches(r,node)),None)
        if rule: return {'kind':'component','component_rule':rule}
        plan=self._effective_export_plan(node)
        cls=CLASS_CONTAINER if node is self.root or is_auto_layout(node) else classify_node(node)
        if plan:
            if plan['renderMode']=='skip': return {'kind':'skip'}
            if plan['renderMode']=='raster':
                asset=self.figma_data.get('_assetManifest',{}).get(plan['assetRef'])
                if not asset: raise UnsupportedFlow(node,'missing raster asset manifest')
                self._diagnose(node,'raster-fallback',plan.get('reason','Producer selected raster rendering'))
                return {'kind':'image','drawable_name':asset['drawableName'],'semantic_label':plan.get('semanticLabel',node.get('characters') if node.get('type')=='TEXT' else None)}
            cls=plan['classification']
        kind='image' if cls in (CLASS_IMAGE,CLASS_IMAGE_GROUP) else cls
        details={'kind':kind}
        if kind=='image': details['drawable_name']=node_to_drawable_name(node)
        return details

    def _collect_flow_island(self,node,ancestor_alpha,viewport=False,explicit_repair=False):
        source_node = node
        node = self.layout_safety.virtual_nodes.get(node['id'], node)
        try:
            if viewport and self.content_top:
                raise UnsupportedFlow(node,'root flow with excluded chrome')
            plan=plan_island(node,self.root,self._flow_details,viewport=viewport)
            if not plan or plan['kind']!='linear':
                if explicit_repair:
                    raise ValueError(f"Requested layoutSafety row {node['id']} is not a native linear row")
                return False
        except UnsupportedFlow as exc:
            if explicit_repair:
                raise ValueError(f"Requested layoutSafety row {node['id']} is unsupported: {exc}") from exc
            self.auto_layout_decisions.append({'node_id':node['id'],'mode':'flat-fallback','failure_node_id':exc.node_id,'reason':exc.reason})
            self._diagnose({'id':exc.node_id},'auto-layout-fallback',f"Island {node['id']}: {exc.reason}; preserve flattened source geometry")
            return False
        bounds=node['absoluteBoundingBox']
        repaired_geometry = quarter_turn_geometry(self.root['absoluteTransform'], node['absoluteTransform'], node['localSize']) if explicit_repair else None
        view={'node':node,'render_as':'linear','flow_plan':plan,'x':0 if viewport else bounds['x']-self.root_bounds['x'],
              'y':0 if viewport else bounds['y']-self.root_bounds['y'],'width':self.root_w if viewport else plan['width'],
              'height':self.effective_h if viewport else plan['height'],'opacity':1 if viewport else ancestor_alpha*node.get('opacity',1),'viewport':viewport}
        if repaired_geometry:
            view.update(repaired_geometry)
        self.collected_views.append(view)
        self._root_flow=viewport
        if not explicit_repair:
            self.auto_layout_decisions.append({'node_id':source_node['id'],'mode':'linear','coordinate_space':'parent-flow','viewport_host':viewport})
        return True

    def _flow_xml(self,plan,parent=None,outer=None,index=0):
        node=plan['node'];kind=plan['kind']
        modes=[plan['widthMode'],plan['heightMode']]
        values=[plan['width'],plan['height']]
        if kind=='text':
            config=self._auto_size_config(node)
            config['anchor']={'policy':'parent-flow','rotation':0}
            for i,axis in enumerate(('width','height')):
                key=axis+'Dp'
                if modes[i]!='FILL' or key in config['requested']:
                    modes[i]='FIXED'
                    values[i]=config['slot'][axis+'_dp']*self.scale
                config['slot'][axis+'_mode']=modes[i]
                if modes[i]=='FILL':
                    config['slot'][axis+'_resolved_at_runtime']=True
        view={'node':node,'render_as':kind,'width':plan['width'],'height':plan['height'],
              'coordinate_space':'parent-flow' if parent else 'root',
              **{k:v for k,v in plan.items() if k in ('component_rule','drawable_name','semantic_label')}}
        uid=self._generate_view_id(view)
        tag=plan['component_rule']['androidClass'] if kind=='component' else {'linear':'LinearLayout','text':'TextView','image':'ImageView'}.get(kind,'View')
        attrs=[f'        android:id="@+id/{uid}"']
        if kind!='image' and any(effect.get('type')=='DROP_SHADOW' for effect in get_visible_effects(node)):
            self._diagnose(node,'omitted-native-shadow','Native shadow omitted to preserve source paint order; exported PNG shadows remain intact')
        if outer and outer.get('viewport'): modes=['FILL','FILL']
        for axis,mode,value in zip(('width','height'),modes,values):
            primary=bool(parent) and (axis=='width')==(parent['orientation']=='horizontal')
            if mode=='FIXED': dimension=f'{value/self.scale:g}dp'
            elif mode=='HUG': dimension='wrap_content'
            elif primary: dimension='0dp'
            else: dimension='match_parent' if parent or outer and outer.get('viewport') else '0dp'
            attrs.append(f'        android:layout_{axis}="{dimension}"')
            if mode=='FILL' and primary: attrs.append('        android:layout_weight="1"')
            if mode=='FILL' and outer and not outer.get('viewport'):
                denominator=self.root_w if axis=='width' else self.effective_h
                attrs.append(f'        app:layout_constraint{axis.title()}_percent="{value/denominator:.6f}"')
        if parent and index:
            side='Left' if parent['orientation']=='horizontal' else 'Top'
            attrs.append(f'        android:layout_margin{side}="{parent["padding"]["itemSpacing"]/self.scale:g}dp"')
        if outer:
            vg=self._get_or_create_guideline(max(0,outer['x'])/self.root_w,'vertical')
            y=outer['y']-self.content_top
            hg=self._get_or_create_guideline(max(0,y)/self.effective_h,'horizontal')
            attrs += [f'        app:layout_constraintStart_toStartOf="@id/{vg}"',f'        app:layout_constraintTop_toTopOf="@id/{hg}"']
            if outer['x']<0: attrs.append(f'        android:translationX="{outer["x"]/self.scale:g}dp"')
            if y<0: attrs.append(f'        android:translationY="{y/self.scale:g}dp"')
        alpha=outer['opacity'] if outer else (1 if kind=='image' else node.get('opacity',1))
        if alpha<1: attrs.append(f'        android:alpha="{alpha:.6g}"')
        if kind=='linear':
            baseline = 'true' if node['id'] in self.layout_safety.rows else 'false'
            attrs += [f'        android:orientation="{plan["orientation"]}"',f'        android:baselineAligned="{baseline}"','        android:layoutDirection="ltr"']
            for side in ('Left','Top','Right','Bottom'):
                attrs.append(f'        android:padding{side}="{plan["padding"]["padding"+side]/self.scale:g}dp"')
            main={'MIN':'left','CENTER':'center_horizontal','MAX':'right'} if plan['orientation']=='horizontal' else {'MIN':'top','CENTER':'center_vertical','MAX':'bottom'}
            cross={'MIN':'top','CENTER':'center_vertical','MAX':'bottom'} if plan['orientation']=='horizontal' else {'MIN':'left','CENTER':'center_horizontal','MAX':'right'}
            attrs.append(f'        android:gravity="{main[plan["primaryAlign"]]}|{cross[plan["crossAlign"]]}"')
            clip='true' if node.get('clipsContent',False) else 'false'
            attrs += [f'        android:clipChildren="{clip}"',f'        android:clipToPadding="{clip}"']
            attrs.extend(self._build_background_attrs(node,uid))
        elif kind=='text': attrs.extend(self._text_attributes(node))
        elif kind=='image': attrs.extend(self._build_image_attrs(view))
        elif kind=='background': attrs.extend(self._build_background_attrs(node,uid))
        elif kind=='component':
            attrs.extend(self._component_attrs(view))
            self.component_decisions.append({'node_id':node['id'],'match':plan['component_rule']['match'],'android_class':tag,'replace_subtree':True,'coordinate_space':'parent-flow'})
        if kind!='component' or not ({'android:contentDescription','android:importantForAccessibility'} & set(plan['component_rule'].get('attributes',{}))):
            attrs.extend(self._accessibility_attrs(view))
        if kind=='linear':
            children=[self._flow_xml(child,plan,index=i) for i,child in enumerate(plan['children'])]
            return '    <LinearLayout\n'+'\n'.join(attrs)+'>\n'+'\n'.join(children)+'\n    </LinearLayout>'
        return f'    <{tag}\n'+'\n'.join(attrs)+' />'

    def _make_unique_id(self, base_id):
        uid = make_unique(base_id, self.used_ids)
        self.used_ids.add(uid)
        return uid

    def _make_unique_drawable_name(self, base_name):
        return make_unique(base_name, self.drawables)

    def _generate_view_id(self, view_info):
        node = view_info['node']
        render_as = view_info['render_as']
        alias = self.component_map.get('viewIds',{}).get(node['id'])
        uid = self._make_unique_id(alias or self._default_view_id(node,render_as))
        klass = view_info['component_rule']['androidClass'] if render_as=='component' else {'text':'TextView','image':'ImageView','linear':'LinearLayout'}.get(render_as,'View')
        self.resource_mapping[node['id']] = {'view_id':uid,'source_name':node.get('name',''),
            'source_type':node.get('type'),'android_class':klass,'render_mode':render_as,
            'explicit_alias':bool(alias),'source_text':node.get('characters') if node.get('type')=='TEXT' else None}
        if render_as=='text':
            self.resource_mapping[node['id']]['auto_size']=self._auto_size_config(node)
        repair = self.layout_safety
        if node['id'] in repair.text:
            requested = repair.text[node['id']]
            source = repair.nodes[node['id']]
            row_child = any(node['id'] in row['childNodeIds'] for row in repair.rows.values())
            intrinsic_rotation = bool(view_info.get('rotation'))
            actual_anchor = ('row-baseline' if row_child else 'transformed-source-center' if intrinsic_rotation
                             else 'parent-flow' if view_info.get('coordinate_space') == 'parent-flow'
                             else requested.get('verticalAnchor', source.get('style', {}).get('textAlignVertical', 'TOP')))
            actual = {'max_text_size_sp': self._auto_size_config(node)['range']['max_text_size_sp'],
                      'source_text_size_sp': source.get('style', {}).get('fontSize', DEFAULT_TEXT_SIZE_SP) / self.scale,
                      'font_scale_policy': 'native-uniform-auto-size',
                      'vertical_anchor': actual_anchor,
                      'coordinate_space':view_info.get('coordinate_space','root')}
            self.resource_mapping[node['id']]['layout_safety'] = repair.record(node['id'], actual)
        elif node['id'] in repair.rows:
            virtual = repair.row_info[node['id']]['virtual']
            actual = {'android_class': 'LinearLayout', 'orientation': 'horizontal',
                      'width_mode': 'HUG' if virtual else 'FIXED', 'height_mode': 'HUG', 'baseline_aligned': True,
                      'child_node_ids': repair.rows[node['id']]['childNodeIds'],
                      'gap_dp': repair.rows[node['id']]['gapDp'], 'anchor': 'source-union-top-left' if virtual else 'source-parent-top-left',
                      'coordinate_space':view_info.get('coordinate_space','root')}
            self.resource_mapping[node['id']]['layout_safety'] = repair.record(node['id'], actual)
            if virtual:
                self.resource_mapping[node['id']].update(source_type='LAYOUT_SAFETY_ROW',
                    source_node_id=None,source_parent_id=repair.rows[node['id']]['parentNodeId'])
        return uid

    def _get_or_create_guideline(self, percent, orientation):
        pct = max(0.0, round(percent, 6))
        pct_str = f"{pct:.6f}"
        guidelines = self.h_guidelines if orientation == 'horizontal' else self.v_guidelines
        prefix = 'gl_h' if orientation == 'horizontal' else 'gl_v'

        if pct_str not in guidelines:
            guidelines[pct_str] = f"{prefix}_{int(round(pct * 1000000))}"
        return guidelines[pct_str]

    def _styled_text_reference(self, node, mapped):
        runs = validated_text_runs(node)
        if not runs or len(runs) == 1:
            return None
        base = node.get('style', {})
        fragments = []
        allowed = {'fontWeight', 'fontStyle', 'fontName', 'fontPostScriptName', 'fontSize'}
        weights={run.get('style',{}).get('fontWeight',400) for run in runs}
        if len(weights)>1 and not weights <= {400,700}:
            self._diagnose(node,'native-text-approximation','Mixed intermediate font weights approximate native normal/bold spans')
        for run in runs:
            style = run.get('style', {})
            differing = {k for k in set(base)|set(style) if base.get(k) != style.get(k)}
            unknown = differing - allowed
            if unknown:
                self._diagnose(node,'native-text-approximation','Per-run '+', '.join(sorted(unknown))+' use base node font/spacing as applicable; supported native spans and full characters retained')
            if 'fontStyle' in differing:
                known={'regular','normal','roman','bold','italic','bolditalic','oblique','boldoblique'}
                if any(re.sub(r'\s+','',s.get('fontStyle','Regular')).lower() not in known for s in (base,style)):
                    self._diagnose(node,'native-text-approximation','Mixed font style variants approximate normal/bold/italic; source runs remain available')
            if mapped and differing and not mapped.get('mixed_family'):
                self._diagnose(node,'native-text-approximation','Mapped base typeface retained; per-run typeface/style differences use supported native spans')
            paints = [f for f in run.get('fills', []) if f.get('visible', True)]
            solid_paints=[paint for paint in paints if paint.get('type')=='SOLID']
            if len(paints)>1 or len(solid_paints)!=len(paints):
                self._diagnose(node,'native-text-approximation','Unsupported per-run paint uses the first visible solid or base text color; editable text retained')
            fragment = escape_android_text(run['characters'])
            base_size, run_size = base.get('fontSize'), style.get('fontSize', base.get('fontSize'))
            if run_size != base_size:
                if all(isinstance(size, (int, float)) and not isinstance(size, bool)
                       and math.isfinite(size) and size > 0 for size in (base_size, run_size)):
                    # Android XML <font size> uses fixed dp. Relative spans retain
                    # native font scaling; quantize ratios to the 1.25/0.8 ladder.
                    log_ratio = math.log(run_size) - math.log(base_size)
                    requested_steps = round(log_ratio / math.log(1.25))
                    steps = max(-32, min(32, requested_steps))
                    tag = 'big' if steps > 0 else 'small'
                    fragment = ('<' + tag + '>') * abs(steps) + fragment + ('</' + tag + '>') * abs(steps)
                    effective_ratio = 1.25 ** steps
                    detail = (f'Run [{run["start"]},{run["end"]}) fontSize {run_size:g}/{base_size:g}: '
                              f'requested ratio {run_size/base_size:g}, effective ratio {effective_ratio:g}, '
                              f'{abs(steps)} native {tag} spans')
                    if steps == requested_steps:
                        error = math.expm1(steps * math.log(1.25) - log_ratio) * 100
                        detail += f', relative error {error:+.3f}%'
                    else:
                        detail += '; nesting capped at 32, requested ratio outside supported approximation range'
                    self._diagnose(node, 'native-text-size-approximation', detail + '; editable text and native font scaling retained')
                else:
                    self._diagnose(node, 'native-text-approximation', 'Per-run fontSize requires a positive base size; native base text size retained')
            if style.get('fontWeight', 400) >= DEFAULT_FONT_WEIGHT_BOLD_THRESHOLD:
                fragment = '<b>'+fragment+'</b>'
            if 'italic' in style.get('fontStyle', '').lower() or 'oblique' in style.get('fontStyle', '').lower():
                fragment = '<i>'+fragment+'</i>'
            if solid_paints:
                color_ref = self._color_reference(node,solid_paints[0])
                fragment = f'<font color="{self.colors[color_ref.removeprefix("@color/")]}">'+fragment+'</font>'
            fragments.append(fragment)
        name = 'text_' + clean_node_id(node['id'])
        self.strings[name] = ''.join(fragments)
        return '@string/'+name

    def _auto_size_config(self, node):
        """Finite native AutoSize configuration; these defaults are policy choices.

        Android chooses the actual size at layout time. No font metrics, source
        labels, or known screen IDs are used to infer a fit here.
        """
        nid=node['id']
        if nid in self.auto_size:
            return self.auto_size[nid]
        source=self._source_nodes.get(nid,node)
        decision=self.layout_safety.text.get(nid,{})
        requested=decision.get('autoSize',{})
        style=source.get('style',{})
        font_size=style.get('fontSize')
        if font_size is None:
            source_sp=DEFAULT_TEXT_SIZE_SP
            self._diagnose(source,'auto-size-source-default','Source font size missing; use a declared 14sp AutoSize maximum, with native measurement required')
        elif type(font_size) not in (int,float) or not math.isfinite(font_size) or font_size<=0:
            raise ValueError(f'Node {nid}: AutoSize requires a finite positive source font size')
        else:
            source_sp=font_size/self.scale
        source_size=source.get('localSize') or source.get('absoluteBoundingBox') or {}
        source_width=source_size.get('width')
        source_height=source_size.get('height')
        dimensions={}
        whitespace=not source.get('characters','').strip()
        for axis,value,key in [('width',source_width,'widthDp'),('height',source_height,'heightDp')]:
            if type(value) not in (int,float) or not math.isfinite(value) or value<0:
                raise ValueError(f'Node {nid}: AutoSize requires finite non-negative source {axis}')
            dimension=requested.get(key,value/self.scale)
            if dimension<=0 and not whitespace:
                raise ValueError(f'Node {nid}: non-empty text has no positive AutoSize {axis} slot; supply explicit autoSize.{key}')
            dimensions[axis+'_dp']=dimension
        maximum=requested.get('maxTextSizeSp',source_sp)
        if 'textSizeSp' in decision:
            maximum=min(maximum,decision['textSizeSp'])
        minimum=requested.get('minTextSizeSp',min(12,maximum/2))
        step=requested.get('stepGranularitySp',.5)
        if not 0<minimum<maximum:
            raise ValueError(f'Node {nid}: AutoSize requires 0 < minTextSizeSp < effective maxTextSizeSp')
        source_max_lines=source.get('maxLines',style.get('maxLines'))
        if source_max_lines is not None and (type(source_max_lines) is not int or source_max_lines<=0):
            raise ValueError(f'Node {nid}: source maxLines must be a positive integer')
        auto=source.get('textAutoResize',style.get('textAutoResize'))
        text=source.get('characters','')
        if 'maxLines' in requested:
            max_lines=requested['maxLines']; lines_source='requested'
        elif source_max_lines is not None:
            max_lines=source_max_lines; lines_source='source-maxLines'
        elif auto=='WIDTH_AND_HEIGHT':
            max_lines=text.count('\n')+1
            lines_source='source-paragraphs' if '\n' in text else 'auto-width-single-line'
        else:
            max_lines=None; lines_source='finite-height-wrap'
        config={'type':'uniform','slot':{**dimensions,'width_mode':'FIXED','height_mode':'FIXED'},
                'range':{'min_text_size_sp':minimum,'max_text_size_sp':maximum,'step_granularity_sp':step},
                'max_lines':max_lines,'max_lines_source':lines_source,
                'source':{'font_size_sp':source_sp,'local_size':source.get('localSize'),
                          'bounds':source.get('absoluteBoundingBox'),'text_auto_resize':auto},
                'requested':dict(requested),'legacy_max_cap_sp':decision.get('textSizeSp'),
                'native_measurement_required':True,'effective_text_size_sp':None,
                'policy_defaults':{'min':'min(12sp, effective maximum / 2)','step_granularity_sp':.5,
                                   'maximum':'original source font size unless explicitly configured'}}
        if not all(dimensions.values()):
            config['zero_geometry_whitespace']=True
            self._diagnose(source,'auto-size-zero-whitespace-slot','Zero-size whitespace text remains native with its zero source slot; no bounds invented')
        self.auto_size[nid]=config
        return config

    def _build_text_attrs(self, node):
        attrs = []
        fills = get_visible_fills(node)
        style = node.get('style', {})
        text = node.get('characters', '')
        self._diagnose_text_style(node)
        mapped = self._font_for(node)
        styled = self._styled_text_reference(node, mapped)
        attrs.append(f'        android:text="{styled or self._string_reference(node,text)}"')
        case_styles=[run.get('style',{}).get('textCase',style.get('textCase','ORIGINAL')) for run in node.get('textRuns',[])] or [style.get('textCase','ORIGINAL')]
        if all(case=='UPPER' for case in case_styles):
            attrs.append('        android:textAllCaps="true"')
        elif 'UPPER' in case_styles:
            self._diagnose(node,'native-text-approximation','Mixed per-run text case retains original editable characters; uniform UPPER alone uses native textAllCaps')
        font_size = style.get('fontSize', DEFAULT_TEXT_SIZE_SP)
        auto_config=self._auto_size_config(node)
        sizes=auto_config['range']
        attrs += [f'        android:textSize="{sizes["max_text_size_sp"]:g}sp"',
                  '        android:autoSizeTextType="uniform"',
                  f'        android:autoSizeMinTextSize="{sizes["min_text_size_sp"]:g}sp"',
                  f'        android:autoSizeMaxTextSize="{sizes["max_text_size_sp"]:g}sp"',
                  f'        android:autoSizeStepGranularity="{sizes["step_granularity_sp"]:g}sp"']
        if auto_config['max_lines'] is not None:
            attrs.append(f'        android:maxLines="{auto_config["max_lines"]}"')
        text_fills = [f for f in fills if f.get('type') == 'SOLID']
        if text_fills:
            attrs.append(f'        android:textColor="{self._color_reference(node,text_fills[0])}"')
        if mapped:
            attrs.append(f'        android:fontFamily="@font/{mapped["resource"]}"')
            if not mapped.get('mixed_family'):
                attrs.append('        android:textStyle="normal"')
        else:
            attrs.append('        android:fontFamily="sans-serif"')
            modes = []
            if not styled and style.get('fontWeight', 400) >= DEFAULT_FONT_WEIGHT_BOLD_THRESHOLD:
                modes.append('bold')
            if not styled and any(s in style.get('fontStyle', '').lower() for s in ('italic', 'oblique')):
                modes.append('italic')
            if modes:
                attrs.append(f'        android:textStyle="{"|".join(modes)}"')
        attrs += ['        android:includeFontPadding="false"',
                  '        android:minWidth="0dp"', '        android:minHeight="0dp"',
                  '        android:padding="0dp"', '        android:fallbackLineSpacing="true"']
        auto = node.get('textAutoResize', style.get('textAutoResize'))
        if auto=='TRUNCATE':
            attrs.append('        android:ellipsize="end"')
        h_map = {'LEFT': 'left', 'CENTER': 'center_horizontal', 'RIGHT': 'right', 'JUSTIFIED': 'left'}
        v_map = {'TOP': 'top', 'CENTER': 'center_vertical', 'BOTTOM': 'bottom'}
        gravity = [h_map.get(style.get('textAlignHorizontal', 'LEFT'), 'left'),
                   v_map.get(self.layout_safety.text.get(node['id'],{}).get('verticalAnchor',style.get('textAlignVertical','TOP')), 'top')]
        attrs.append(f'        android:gravity="{"|".join(gravity)}"')
        spacing = style.get('letterSpacing', 0)
        if spacing and font_size:
            attrs.append(f'        android:letterSpacing="{spacing / font_size:.6g}"')
        raw_height = style.get('lineHeightRaw', {})
        uniform_weight = len({r.get('style', {}).get('fontWeight',400) for r in node.get('textRuns',[])}) <= 1
        if not mapped and (not styled or uniform_weight) and style.get('fontWeight', 400) not in (400, 700):
            attrs.append(f'        android:textFontWeight="{int(style.get("fontWeight", 400))}"')
            self._diagnose(node, 'font-weight-api', 'Explicit fallback font weight requires Android API 28+.')
        if raw_height.get('unit') not in (None,'AUTO') or (not raw_height and style.get('lineHeightPx') and style.get('lineHeightUnit')!='INTRINSIC_%'):
            self._diagnose(node,'auto-size-line-height-approximation','Fixed source line height/extra spacing omitted so native AutoSize and international fallback font metrics can fit the finite slot')
        return attrs

    def _build_image_attrs(self, view_info):
        # A LINE asset already includes its stroke and endpoints in renderBounds.
        # Fitting its aspect ratio again makes a rounded subpixel stroke width
        # shorten the entire line. Fill the intended render box on both axes.
        is_line = view_info['node'].get('type') == 'LINE'
        # Full-width images (≥95% of frame width) use fitXY to stretch-fill
        # without aspect-ratio gaps. Other narrower images keep fitCenter.
        is_full_width = view_info['width'] >= self.root_w * 0.95
        scale_type = 'fitXY' if is_line or is_full_width else 'fitCenter'
        attrs = [
            f'        android:src="@drawable/{view_info.get("drawable_name", "")}"',
            f'        android:scaleType="{scale_type}"',
        ]
        return attrs

    def _build_background_attrs(self, node, view_id, crop_top_dp=0):
        fills, strokes = get_visible_fills(node), get_visible_strokes(node)
        radius = node.get('cornerRadius', 0) / self.scale
        radii = node.get('rectangleCornerRadii')
        radii = [r / self.scale for r in radii] if radii is not None else None
        stroke = next((p for p in strokes if p.get('type') == 'SOLID'), None)
        stroke_color = self._color_reference(node,stroke,'strokes') if stroke else None
        stroke_width = node.get('strokeWeight', 1) / self.scale if stroke else 0
        if not fills and not stroke:
            return []
        fill = fills[0] if fills else {'type': 'SOLID', 'color': {'a': 0}}
        kind = fill.get('type')
        if kind == 'SOLID' and not (radius or radii is not None or stroke):
            return [f'        android:background="{self._color_reference(node,fill)}"']
        if kind == 'SOLID':
            xml = generate_solid_shape_xml(self._color_reference(node,fill), radius, stroke_color, stroke_width, radii)
        elif kind in ('GRADIENT_LINEAR', 'GRADIENT_RADIAL'):
            bounds = node.get('absoluteBoundingBox', {})
            xml = generate_gradient_xml(fill, radius, stroke_color, stroke_width, radii,
                                        bounds.get('width', 0), bounds.get('height', 0), self.scale, node.get('id'))
        else:
            return []
        if not xml:
            return []
        name = self._make_unique_drawable_name(f"bg_{clean_node_id(node['id'])}")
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

    def _native_text_xml(self, view):
        """Place a finite local AutoSize slot while retaining source alignment anchors."""
        node=view['node']; style=node.get('style',{})
        config=self._auto_size_config(node); slot=config['slot']
        width=slot['width_dp']*self.scale; height=slot['height_dp']*self.scale
        rotation=view.get('rotation',0)
        horizontal=style.get('textAlignHorizontal','LEFT')
        vertical=self.layout_safety.text.get(node['id'],{}).get('verticalAnchor',style.get('textAlignVertical','TOP'))
        if rotation:
            center_x=view['x']+view['width']/2
            center_y=view['y']+view['height']/2
            x=center_x-width/2; y=center_y-height/2-self.content_top
            config['anchor']={'policy':'transformed-source-center','x':center_x,'y':center_y,'rotation':rotation}
        else:
            alpha={'LEFT':0,'CENTER':.5,'RIGHT':1}.get(horizontal,0)
            beta={'TOP':0,'CENTER':.5,'BOTTOM':1}.get(vertical,0)
            anchor_x=view['x']+alpha*view['width']
            anchor_y=view['y']+beta*view['height']
            x=anchor_x-alpha*width; y=anchor_y-beta*height-self.content_top
            config['anchor']={'policy':'source-box-alignment','horizontal':horizontal,'vertical':vertical,'x':anchor_x,'y':anchor_y}
        uid=self._generate_view_id(view)
        attrs=[f'        android:id="@+id/{uid}"',
               f'        android:layout_width="{slot["width_dp"]:g}dp"',
               f'        android:layout_height="{slot["height_dp"]:g}dp"']
        # In ConstraintLayout, literal 0dp means match-constraint. Zero whitespace
        # dimensions therefore receive an explicit zero-percent finite slot.
        for axis in ('width','height'):
            if slot[axis+'_dp']==0:
                attrs.append(f'        app:layout_constraint{axis.title()}_percent="0"')
        vg=self._get_or_create_guideline(max(0,x)/self.root_w,'vertical')
        hg=self._get_or_create_guideline(max(0,y)/self.effective_h,'horizontal')
        attrs += [f'        app:layout_constraintStart_toStartOf="@id/{vg}"',
                  f'        app:layout_constraintTop_toTopOf="@id/{hg}"']
        if x<0:attrs.append(f'        android:translationX="{x/self.scale:g}dp"')
        if y<0:attrs.append(f'        android:translationY="{y/self.scale:g}dp"')
        if rotation:attrs.append(f'        android:rotation="{rotation:g}"')
        if view['opacity']<1:attrs.append(f'        android:alpha="{view["opacity"]:.6g}"')
        attrs.extend(self._text_attributes(node)); attrs.extend(self._accessibility_attrs(view))
        self.resource_mapping[node['id']]['source_geometry']={
            'local_size':self._source_nodes.get(node['id'],node).get('localSize'),
            'absolute_transform':node.get('absoluteTransform'),'absolute_bounds':node.get('absoluteBoundingBox'),
            'text_auto_resize':config['source']['text_auto_resize'],'effective_sizing':'finite-auto-size-slot'}
        return '    <TextView\n'+'\n'.join(attrs)+' />'

    def _generate_layout_xml(self):
        view_xmls = []
        self._prepare_text_styles()

        for view_info in self.collected_views:
            node = view_info['node']
            if view_info['render_as']=='linear':
                view_xmls.append(self._flow_xml(view_info['flow_plan'],outer=view_info))
                continue
            if view_info['render_as'] == 'text':
                view_xmls.append(self._native_text_xml(view_info))
                continue
            x_pct = max(0, view_info['x'] / self.root_w)
            adj_y = view_info['y'] - self.content_top
            y_pct = max(0, adj_y / self.effective_h)
            w_pct = view_info['width'] / self.root_w
            h_pct = view_info['height'] / self.effective_h

            h_guide = self._get_or_create_guideline(y_pct, 'horizontal')
            v_guide = self._get_or_create_guideline(x_pct, 'vertical')

            view_id = self._generate_view_id(view_info)
            render_as = view_info['render_as']

            tag = view_info['component_rule']['androidClass'] if render_as=='component' else 'ImageView' if render_as=='image' else 'View'

            attrs = [
                f'        android:id="@+id/{view_id}"',
                '        android:layout_width="0dp"',
                '        android:layout_height="0dp"',
            ]

            if view_info['x'] < 0:
                attrs.append(f'        android:translationX="{view_info["x"] / self.scale:g}dp"')
            if adj_y < 0:
                attrs.append(f'        android:translationY="{adj_y / self.scale:g}dp"')
            if view_info['opacity'] < 1.0:
                attrs.append(f'        android:alpha="{view_info["opacity"]:.6g}"')

            if render_as == 'image':
                attrs.extend(self._build_image_attrs(view_info))
            elif render_as == 'component':
                attrs.extend(self._component_attrs(view_info))
                if view_info.get('rotation'):
                    attrs.append(f'        android:rotation="{view_info["rotation"]}"')
            elif render_as == 'background':
                attrs.extend(self._build_background_attrs(view_info['node'], view_id,
                                                         view_info.get('background_crop_dp', 0)))

            if render_as != 'component' or not ({'android:contentDescription','android:importantForAccessibility'} & set(view_info['component_rule'].get('attributes',{}))):
                attrs.extend(self._accessibility_attrs(view_info))
            else:
                self.resource_mapping[node['id']]['accessibility']={'status':'configured','source':'explicit-component-attributes'}

            # These views are flattened siblings. Native elevation would reorder
            # a shadowed card above its own text and icons. Keep Figma paint order;
            # raster assets already contain their exported shadow pixels.

            attrs.append(f'        app:layout_constraintWidth_percent="{w_pct:.6f}"')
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
        if not self.content_top and not self._root_flow:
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
    parser.add_argument('--component-map', help='Explicit component/token/ID/accessibility map JSON')
    parser.add_argument('--font-map', help='JSON font mapping: {fonts:[{family,style,path,resource?}]}')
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
            font_map=args.font_map,
            component_map=args.component_map,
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
    omitted_shadows = [v['node']['id'] for v in converter.collected_views
                       if v['render_as'] not in ('image', 'image_group')
                       and any(e.get('type') == 'DROP_SHADOW'
                               for e in get_visible_effects(v['node']))]
    if omitted_shadows:
        print(f"Warning: {len(omitted_shadows)} native node(s) omit DROP_SHADOW "
              "to preserve flattened paint order; exported PNG shadows remain intact. "
              f"Node IDs: {', '.join(omitted_shadows)}")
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
    layout_path = os.path.join(layout_dir, f"layout_{clean_node_id(node_id)}.xml")
    with open(layout_path, 'w') as f:
        f.write(layout_xml)
    print(f"Layout: {layout_path}")

    converter.write_resources(args.output_dir)
    for diagnostic in converter.diagnostics:
        print(f"Warning [{diagnostic['code']}] Node {diagnostic['node_id']}: {diagnostic['message']}")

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
