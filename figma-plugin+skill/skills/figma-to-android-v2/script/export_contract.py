"""Validation and asset traversal for plugin export v1 and unversioned exports.

Unknown fields are preserved. Legacy exports retain their inferred classification;
v1 exports use the producer's explicit render plan as the source of truth.
"""
import math
import re

_CLASSES = {'text', 'image', 'image_group', 'background', 'container', 'skip'}
_MODES = {'native', 'raster', 'skip'}


def _require(test, message):
    if not test:
        raise ValueError(message + '. Re-export the frame with a supported exporter.')


def _number(value):
    return isinstance(value, (float, int)) and not isinstance(value, bool) and math.isfinite(value)


def _rect(value, label):
    _require(isinstance(value, dict) and all(_number(value.get(k)) for k in ('x', 'y', 'width', 'height')),
             f'{label}: expected finite rectangle')
    _require(value['width'] >= 0 and value['height'] >= 0, f'{label}: negative dimensions')


def _version(data, label='schemaVersion'):
    value = data.get('schemaVersion', 0)
    _require(type(value) is int and value in (0, 1), f'Unsupported {label} {value!r}; supported versions are 0 (legacy) and 1')
    return value


def select_frames(data, node_id=None):
    """Return (source root ID, single-frame payload) pairs; never guess a root."""
    _require(isinstance(data, dict), 'Plugin export must be a JSON object')
    if '_exportBatch' in data:
        batch = data['_exportBatch']
        _require(isinstance(batch, dict), '_exportBatch must be an object')
        _require(_version(batch, 'batch schemaVersion') == 1, 'Batch exports require schemaVersion 1')
        _require(isinstance(batch.get('exporterVersion'), str), 'Batch exporterVersion must be a string')
        _require(isinstance(data.get('frames'), list) and data['frames'], 'Batch frames must be a nonempty array')
        frames = []
        for frame in data['frames']:
            _require(isinstance(frame, dict) and '_exportBatch' not in frame, 'Batch frames must be single-frame payloads')
            frames.extend(select_frames(frame))
    else:
        version = _version(data)
        nodes = data.get('nodes')
        _require(isinstance(nodes, dict) and nodes, 'nodes must be a nonempty object')
        _require(version == 0 or len(nodes) == 1, 'Version 1 payload must contain one frame')
        frames = [(key, dict(data, nodes={key: value})) for key, value in nodes.items()]
    ids = [key for key, _ in frames]
    _require(len(set(ids)) == len(ids), 'Duplicate frame node IDs')
    if node_id is not None:
        frames = [frame for frame in frames if frame[0] == node_id]
        _require(bool(frames), f'Node {node_id!r} not found; available frames: {ids}')
    return frames


def _style(style, label):
    _require(isinstance(style, dict), f'{label}: expected text style')
    _require(isinstance(style.get('fontFamily'), str) and isinstance(style.get('fontStyle'), str), f'{label}: missing font family/style')
    for key in ('fontWeight', 'fontSize', 'letterSpacing', 'lineHeightPx'):
        _require(_number(style.get(key)), f'{label}: invalid {key}')
    for key in ('letterSpacingRaw', 'lineHeightRaw'):
        _require(isinstance(style.get(key), dict), f'{label}: missing {key}')


def _runs(node):
    label = f"Node {node['id']}"
    text, runs = node.get('characters'), node.get('textRuns')
    _require(isinstance(text, str) and isinstance(runs, list), f'{label}: characters/textRuns required')
    _require(isinstance(node.get('textAutoResize'), str), f'{label}: textAutoResize required')
    _style(node.get('style'), label)
    encoded, cursor = text.encode('utf-16-le'), 0
    for run in runs:
        _require(isinstance(run, dict), f'{label}: invalid text run')
        start, end = run.get('start'), run.get('end')
        _require(type(start) is int and type(end) is int and start == cursor and end > start and end * 2 <= len(encoded),
                 f'{label}: textRuns must contiguously cover UTF-16 offsets')
        try:
            segment = encoded[start*2:end*2].decode('utf-16-le')
        except UnicodeDecodeError as error:
            raise ValueError(f'{label}: text run splits a UTF-16 surrogate pair') from error
        _require(run.get('characters') == segment, f'{label}: text run characters disagree with UTF-16 range')
        _require(isinstance(run.get('fills'), list), f'{label}: text run fills must be an array')
        _style(run.get('style'), label)
        cursor = end
    _require(cursor * 2 == len(encoded), f'{label}: textRuns do not cover characters')


def validate_export(data, node_id=None):
    """Validate selected frame content after checking every envelope/version/ID.

    An explicit selection isolates node geometry, text, plans, and assets in the
    selected frame. Batch envelope/version and duplicate root IDs still fail.
    """
    frames = select_frames(data, node_id)
    for root_id, frame in frames:
        version = _version(frame)
        if version == 1:
            _require('_exportedImages' in frame, '_exportedImages is required for version 1')
            _require(len(frame['nodes']) == 1, 'Version 1 payload must contain one frame')
            _require(isinstance(frame.get('exporterVersion'), str), 'exporterVersion must be a string')
            _require(isinstance(frame.get('capabilities'), list) and all(isinstance(x, str) for x in frame['capabilities']), 'capabilities must be an array of strings')
        if '_exportWarnings' in frame:
            _require(isinstance(frame['_exportWarnings'], list) and all(isinstance(x, str) for x in frame['_exportWarnings']), '_exportWarnings must be an array of strings')
        if version == 1 and '_frameScreenshot' in frame:
            _require(isinstance(frame['_frameScreenshot'], str), '_frameScreenshot must be a base64 string')
        images = frame.get('_exportedImages', {})
        _require(isinstance(images, dict) and all(isinstance(v, str) for v in images.values()), '_exportedImages must be an object of base64 strings')
        wrapper = frame['nodes'][root_id]
        _require(isinstance(wrapper, dict) and isinstance(wrapper.get('document'), dict), f'Node {root_id}: missing document')
        nodes, clean_ids = {}, set()
        def visit(node):
            _require(isinstance(node, dict) and isinstance(node.get('id'), str) and node['id'], 'Every node requires a nonempty string id')
            nid = node['id']
            _require(nid not in nodes, f'Duplicate node ID {nid}')
            clean_id = nid.replace(':', '_').replace(';', '_').lower()
            _require(bool(re.fullmatch(r'[a-z0-9_]+', clean_id)), f'Node {nid}: unsafe node ID')
            _require(clean_id not in clean_ids, f'Node {nid}: Android identifier collision')
            clean_ids.add(clean_id)
            nodes[nid] = node
            _require(isinstance(node.get('type'), str), f'Node {nid}: type must be a string')
            if 'absoluteBoundingBox' in node:
                _rect(node['absoluteBoundingBox'], f'Node {nid} bounds')
            if version == 1:
                _require(isinstance(node.get('name'), str) and isinstance(node.get('visible'), bool), f'Node {nid}: name/visible required')
                _rect(node.get('absoluteBoundingBox'), f'Node {nid} bounds')
                size = node.get('localSize')
                _require(isinstance(size, dict) and all(_number(size.get(k)) and size[k] >= 0 for k in ('width', 'height')), f'Node {nid}: invalid localSize')
                transform = node.get('absoluteTransform')
                _require(isinstance(transform, list) and len(transform) == 2 and all(isinstance(row, list) and len(row) == 3 and all(_number(x) for x in row) for row in transform), f'Node {nid}: invalid absoluteTransform')
                if node.get('absoluteRenderBounds') is not None:
                    _rect(node['absoluteRenderBounds'], f'Node {nid} render bounds')
                if node['type'] == 'TEXT':
                    _runs(node)
            children = node.get('children', [])
            _require(isinstance(children, list), f'Node {nid}: children must be an array')
            for child in children:
                visit(child)
        root = wrapper['document']
        visit(root)
        _require(root['id'] == root_id, f'Frame key {root_id} disagrees with document ID {root["id"]}')
        if version == 0:
            continue
        manifest, plan = frame.get('_assetManifest'), frame.get('_exportPlan')
        _require(isinstance(manifest, dict) and isinstance(plan, dict), '_assetManifest and _exportPlan must be objects')
        names = set()
        for nid, meta in manifest.items():
            _require(nid in nodes and isinstance(meta, dict), f'Asset {nid}: unknown node or invalid metadata')
            name = meta.get('drawableName')
            expected = 'img_' + nid.replace(':', '_').replace(';', '_').lower()
            _require(isinstance(name, str) and re.fullmatch(r'img_[a-z0-9_]+', name) and name == expected, f'Asset {nid}: unsafe or unstable drawableName {name!r}')
            _require(name not in names, f'Asset {nid}: duplicate drawableName {name}')
            names.add(name)
            for key in ('width', 'height'):
                _require(type(meta.get(key)) is int and meta[key] > 0, f'Asset {nid}: invalid {key}')
            _require(_number(meta.get('exportScale')) and meta['exportScale'] > 0, f'Asset {nid}: invalid exportScale')
            for key in ('logicalBounds', 'renderBounds'):
                _rect(meta.get(key), f'Asset {nid} {key}')
            _require(meta['logicalBounds'] == nodes[nid]['absoluteBoundingBox'], f'Asset {nid}: logicalBounds disagree with node')
        for nid, entry in plan.items():
            _require(nid in nodes and isinstance(entry, dict), f'Plan {nid}: unknown node or invalid entry')
            _require(isinstance(entry.get('classification'), str) and entry['classification'] in _CLASSES and isinstance(entry.get('renderMode'), str) and entry['renderMode'] in _MODES, f'Plan {nid}: invalid classification/renderMode')
            _require(entry.get('classification') != 'text' or nodes[nid]['type'] == 'TEXT', f'Plan {nid}: text classification requires a TEXT node')
            _require(entry.get('classification') != 'skip' or entry.get('renderMode') == 'skip', f'Plan {nid}: skip classification must skip rendering')
            for key in ('reason', 'semanticLabel'):
                _require(key not in entry or isinstance(entry[key], str), f'Plan {nid}: {key} must be a string')
            if 'assetRef' in entry:
                _require(entry['assetRef'] == nid and nid in manifest and nid in images, f'Plan {nid}: invalid or missing assetRef')
        def check(node, covered=False):
            if not node.get('visible', True):
                return
            nid = node['id']
            _require(nid in plan, f'Node {nid}: missing render plan')
            entry = plan[nid]
            if covered:
                _require(entry['renderMode'] == 'skip', f'Plan {nid}: descendant of raster node must skip rendering')
            elif entry['renderMode'] == 'raster':
                _require(entry.get('assetRef') == nid and nid in manifest and nid in images, f'Plan {nid}: raster asset is missing')
            elif entry['renderMode'] == 'native':
                _require(entry['classification'] not in ('image', 'image_group'), f'Plan {nid}: image classification requires raster mode')
                _require('assetRef' not in entry, f'Plan {nid}: native node cannot reference a raster asset')
            for child in node.get('children', []):
                check(child, covered or entry['renderMode'] == 'raster')
        check(root)
        rendered = {node['id'] for node, _ in asset_entries(frame, root)}
        _require(set(manifest) == rendered and set(images) == rendered, 'Asset manifest/images must exactly match rendered raster nodes')


def asset_entries(data, root):
    """Return required PNG leaves, stopping at raster ancestors and hidden nodes."""
    if data.get('schemaVersion', 0) == 0:
        from figma_utils import collect_export_nodes
        return collect_export_nodes(root)
    plan, manifest, entries = data['_exportPlan'], data['_assetManifest'], []
    def visit(node):
        if not node.get('visible', True):
            return
        entry = plan[node['id']]
        if entry['renderMode'] == 'raster':
            entries.append((node, manifest[entry['assetRef']]['drawableName']))
            return
        if entry['renderMode'] == 'skip':
            return
        for child in node.get('children', []):
            visit(child)
    visit(root)
    return entries
