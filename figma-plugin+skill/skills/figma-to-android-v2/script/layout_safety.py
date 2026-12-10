"""Explicit, source-preserving native text layout repairs.

This module validates caller decisions. It never infers text relationships from
names, IDs, nearby geometry, or font metrics.
"""
import copy
import hashlib
import json
import math
from pathlib import Path

from figma_utils import quarter_turn_geometry, relative_transform, validated_text_runs


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def select_component_map(config, frame_id):
    """Select an explicit frame entry before ordinary component-map validation."""
    if config is None:
        return {}, None, None
    if isinstance(config, (str, Path)):
        config = json.loads(Path(config).read_text())
    original = copy.deepcopy(config)
    if isinstance(config, dict) and 'frames' in config:
        if (set(config) != {'schemaVersion', 'frames'} or type(config['schemaVersion']) is not int
                or config['schemaVersion'] != 1 or not isinstance(config['frames'], dict)
                or not config['frames'] or any(not isinstance(k, str) or not k or not isinstance(v, dict)
                                              for k, v in config['frames'].items())):
            raise ValueError('Frame component map requires only schemaVersion:1 and frames:{frameId:single-frame-map}')
        if frame_id not in config['frames']:
            raise ValueError(f'Frame component map has no explicit entry for {frame_id}; use an empty map for an unchanged frame')
        selected = copy.deepcopy(config['frames'][frame_id])
        mode = 'frames'
    else:
        selected = copy.deepcopy(config)
        mode = 'single-frame'
    provenance = {'selection_mode': mode, 'frame_id': frame_id,
                  'source_sha256': _hash(original), 'selected_sha256': _hash(selected)}
    return selected, original, provenance


class LayoutSafety:
    """Validated text overrides and independently renderable horizontal text rows."""
    def __init__(self, config, root, classify, is_excluded, scale):
        self.requested = copy.deepcopy(config)
        self.text = {}
        self.rows = {}
        self.row_info = {}
        self.nodes = {}
        self.parents = {}
        self.virtual_nodes = {}
        self.actual = {'text': {}, 'rows': []}
        self.root = root
        self.scale = scale
        if config is None:
            return

        def index(node, parent=None):
            nid = node.get('id')
            if nid in self.nodes:
                raise ValueError(f'layoutSafety source has duplicate node ID {nid}')
            self.nodes[nid] = node
            self.parents[nid] = parent
            for child in node.get('children', []):
                index(child, node)
        index(root)
        if not isinstance(config, dict) or set(config) - {'text', 'rows'}:
            raise ValueError('layoutSafety accepts only text and rows')
        text = config.get('text', {})
        rows = config.get('rows', [])
        if not isinstance(text, dict) or not isinstance(rows, list) or not (text or rows):
            raise ValueError('layoutSafety requires at least one text override or row repair')

        def path(node):
            result = [node]
            while self.parents[result[-1]['id']] is not None:
                result.append(self.parents[result[-1]['id']])
            return list(reversed(result))

        def native(node, expected):
            chain = path(node)
            if is_excluded(chain):
                raise ValueError(f"layoutSafety node {node['id']} is hidden or excluded from this conversion")
            for ancestor in chain[:-1]:
                if classify(ancestor)['kind'] in ('image', 'image_group', 'component', 'skip'):
                    raise ValueError(f"layoutSafety node {node['id']} conflicts with raster/replacement ancestor {ancestor['id']}")
            if classify(node)['kind'] != expected:
                raise ValueError(f"layoutSafety node {node['id']} is not native {expected} or has a conflicting component replacement")

        def geometry(node):
            try:
                result = quarter_turn_geometry(root['absoluteTransform'], node['absoluteTransform'], node['localSize'])
                if result['rotation'] != 0:
                    raise ValueError('rotated node')
                if not all(math.isfinite(result[k]) for k in ('x', 'y', 'width', 'height')):
                    raise ValueError('nonfinite geometry')
                return result
            except (KeyError, TypeError, IndexError, ValueError) as exc:
                raise ValueError(f"layoutSafety node {node['id']} requires known unrotated rigid source geometry: {exc}") from exc

        def reason(entry):
            if not isinstance(entry.get('reason'), str) or not entry['reason'].strip():
                raise ValueError('layoutSafety decisions require a non-empty reason')

        for nid, entry in text.items():
            if not isinstance(nid, str) or nid not in self.nodes or self.nodes[nid].get('type') != 'TEXT':
                raise ValueError(f'layoutSafety text node {nid} does not identify source TEXT')
            if not isinstance(entry, dict) or set(entry) - {'textSizeSp', 'verticalAnchor', 'autoSize', 'reason'} or not ({'textSizeSp', 'verticalAnchor', 'autoSize'} & set(entry)):
                raise ValueError('layoutSafety text entry requires autoSize, textSizeSp and/or verticalAnchor plus reason')
            reason(entry)
            size = entry.get('textSizeSp')
            if 'textSizeSp' in entry and (type(size) not in (int, float) or not math.isfinite(size) or size <= 0):
                raise ValueError('layoutSafety textSizeSp must be finite and positive')
            if 'autoSize' in entry:
                auto = entry['autoSize']
                fields = {'widthDp', 'heightDp', 'minTextSizeSp', 'maxTextSizeSp', 'stepGranularitySp', 'maxLines'}
                if not isinstance(auto, dict) or set(auto) - fields:
                    raise ValueError('layoutSafety autoSize accepts only finite slot/range/granularity/maxLines settings')
                for key, value in auto.items():
                    if key == 'maxLines':
                        if type(value) is not int or value <= 0:
                            raise ValueError('layoutSafety autoSize maxLines must be a positive integer')
                    elif type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                        raise ValueError(f'layoutSafety autoSize {key} must be finite and positive')
            node = self.nodes[nid]
            native(node, 'text')
            validated_text_runs(node)
            if 'verticalAnchor' in entry:
                if entry['verticalAnchor'] not in ('TOP', 'CENTER', 'BOTTOM'):
                    raise ValueError('layoutSafety verticalAnchor must be TOP, CENTER or BOTTOM')
                geometry(node)
                if any(ancestor.get('layoutMode') in ('HORIZONTAL', 'VERTICAL', 'GRID') for ancestor in path(node)[:-1]):
                    raise ValueError(f'layoutSafety verticalAnchor for {nid} conflicts with parent flow positioning')
            self.text[nid] = copy.deepcopy(entry)

        row_children = set()
        row_specs = []
        for entry in rows:
            if not isinstance(entry, dict) or set(entry) != {'parentNodeId', 'childNodeIds', 'gapDp', 'reason'}:
                raise ValueError('layoutSafety row requires parentNodeId, ordered childNodeIds, gapDp and reason')
            reason(entry)
            nid = entry['parentNodeId']
            children = entry['childNodeIds']
            gap = entry['gapDp']
            if not isinstance(nid, str) or nid not in self.nodes:
                raise ValueError(f'layoutSafety row parent {nid} is missing')
            if (not isinstance(children, list) or len(children) < 2 or any(not isinstance(c, str) for c in children)
                    or len(set(children)) != len(children) or row_children & set(children)):
                raise ValueError('layoutSafety rows require at least two distinct, non-overlapping ordered child IDs')
            if type(gap) not in (int, float) or not math.isfinite(gap) or gap < 0:
                raise ValueError('layoutSafety row gapDp must be finite and non-negative')
            parent = self.nodes[nid]
            if parent.get('type') not in ('FRAME', 'GROUP'):
                raise ValueError(f'layoutSafety row {nid} requires a FRAME/GROUP source parent')
            if parent.get('layoutMode', 'NONE') != 'NONE':
                raise ValueError(f'layoutSafety row {nid} requires source layoutMode NONE')
            native(parent, 'container')
            parent_geometry = geometry(parent)
            if parent_geometry['width'] <= 0 or parent_geometry['height'] <= 0:
                raise ValueError(f'layoutSafety row {nid} requires positive source dimensions')
            visible = [child for child in parent.get('children', []) if child.get('visible', True)]
            visible_ids=[child['id'] for child in visible]
            if not set(children) <= set(visible_ids):
                raise ValueError(f'layoutSafety row {nid} must select visible immediate children')
            positions=sorted(visible_ids.index(cid) for cid in children)
            if positions != list(range(positions[0],positions[-1]+1)):
                raise ValueError(f'layoutSafety row {nid} requires contiguous source z-order siblings')
            is_virtual=parent is root or set(children)!=set(visible_ids)
            for cid in children:
                child = self.nodes[cid]
                if self.parents[cid] is not parent or child.get('type') != 'TEXT':
                    raise ValueError(f'layoutSafety row child {cid} must be immediate TEXT')
                native(child, 'text')
                geometry(child)
                validated_text_runs(child)
                relative = relative_transform(parent['absoluteTransform'], child['absoluteTransform'])
                if any(abs(relative[r][c] - (1 if r == c else 0)) > 1e-5 for r in range(2) for c in range(2)):
                    raise ValueError(f'layoutSafety row child {cid} has unsafe relative affine geometry')
                if 'verticalAnchor' in self.text.get(cid, {}):
                    raise ValueError(f'layoutSafety row child {cid} verticalAnchor conflicts with baseline flow')
            row_id=('layout_safety_row_'+_hash([nid,children])[:24]) if is_virtual else nid
            if row_id in self.rows or is_virtual and row_id in self.nodes:
                raise ValueError(f'layoutSafety row identity {row_id} is duplicated or reserved')
            self.rows[row_id] = copy.deepcopy(entry)
            self.row_info[row_id]={'virtual':is_virtual,'source_parent_id':nid,
                                   'original_child_bounds':{cid:copy.deepcopy(self.nodes[cid].get('absoluteBoundingBox')) for cid in children}}
            row_specs.append((row_id,entry,is_virtual))
            row_children.update(children)

        # Effective fields exist only on a separate tree used by the flow planner.
        # Source nodes, styles, runs, plans and PNGs remain untouched.
        virtual = copy.deepcopy(root)
        def virtual_index(node):
            self.virtual_nodes[node['id']] = node
            for child in node.get('children', []):
                virtual_index(child)
        virtual_index(virtual)
        for row_id, entry, is_virtual in row_specs:
            source_parent=self.virtual_nodes[entry['parentNodeId']]
            if is_virtual:
                children=[self.virtual_nodes[cid] for cid in entry['childNodeIds']]
                boxes=[geometry(self.nodes[cid]) for cid in entry['childNodeIds']]
                x=min(box['x'] for box in boxes); y=min(box['y'] for box in boxes)
                width=max(box['x']+box['width'] for box in boxes)-x
                height=max(box['y']+box['height'] for box in boxes)-y
                transform=root['absoluteTransform']
                absolute=[[transform[r][0],transform[r][1],transform[r][0]*x+transform[r][1]*y+transform[r][2]] for r in range(2)]
                absolute_boxes=[child['absoluteBoundingBox'] for child in children]
                ax=min(box['x'] for box in absolute_boxes); ay=min(box['y'] for box in absolute_boxes)
                bounds={'x':ax,'y':ay,'width':max(box['x']+box['width'] for box in absolute_boxes)-ax,
                        'height':max(box['y']+box['height'] for box in absolute_boxes)-ay}
                row={'id':row_id,'name':'','type':'FRAME','visible':True,'children':children,
                     'localSize':{'width':width,'height':height},'absoluteTransform':absolute,
                     'absoluteBoundingBox':bounds,'fills':[],'strokes':[],'opacity':1,
                     'layoutMode':'NONE','layoutPositioning':'AUTO','clipsContent':False}
                insertion=min(i for i,child in enumerate(source_parent['children']) if child['id'] in entry['childNodeIds'])
                source_parent['children']=[child for child in source_parent['children'] if child['id'] not in entry['childNodeIds']]
                source_parent['children'].insert(insertion,row)
                self.virtual_nodes[row_id]=row
                self.row_info[row_id]['root_union']={'x':x,'y':y,'width':width,'height':height}
            else:
                row=self.virtual_nodes[row_id]
                row['children']=[self.virtual_nodes[cid] for cid in entry['childNodeIds']]
            row.update(layoutMode='HORIZONTAL', layoutWrap='NO_WRAP',
                       layoutSizingHorizontal='HUG' if is_virtual else 'FIXED',layoutSizingVertical='HUG',
                       primaryAxisAlignItems='MIN',counterAxisAlignItems='MIN',
                       paddingLeft=0,paddingTop=0,paddingRight=0,paddingBottom=0,
                       itemSpacing=entry['gapDp']*scale)
            for child in row['children']:
                child.update(layoutSizingHorizontal='HUG',layoutSizingVertical='HUG',textAutoResize='WIDTH_AND_HEIGHT')

    def source_geometry(self, nid):
        if nid in self.row_info and self.row_info[nid]['virtual']:
            info = self.row_info[nid]
            parent = self.nodes[info['source_parent_id']]
            return {'source_union': copy.deepcopy(info['root_union']),
                    'original_child_bounds': copy.deepcopy(info['original_child_bounds']),
                    'source_parent_geometry': {key: copy.deepcopy(parent.get(key)) for key in
                                               ('absoluteBoundingBox', 'localSize', 'absoluteTransform', 'layoutMode')}}
        node = self.nodes.get(nid,self.virtual_nodes.get(nid))
        return {key: copy.deepcopy(node.get(key)) for key in ('absoluteBoundingBox', 'localSize', 'absoluteTransform', 'textAutoResize', 'layoutMode')}

    def record(self, nid, actual):
        """Return an auditable per-node record after an actual render path is chosen."""
        if nid in self.text:
            record = {'requested': copy.deepcopy(self.text[nid]), 'actual': actual,
                      'source_geometry': self.source_geometry(nid)}
            self.actual['text'][nid] = record
            return record
        if nid in self.rows:
            record = {'parent_node_id': nid, 'requested': copy.deepcopy(self.rows[nid]),
                      'actual': actual, 'source_geometry': self.source_geometry(nid),
                      'source_layout_mode': self.nodes[self.rows[nid]['parentNodeId']].get('layoutMode', 'NONE'),
                      **copy.deepcopy(self.row_info[nid]),
                      'decision_source': 'explicit-layout-safety'}
            self.actual['rows'].append(record)
            return record
        return None
