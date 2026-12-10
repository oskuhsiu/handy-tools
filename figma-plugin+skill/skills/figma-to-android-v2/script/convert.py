#!/usr/bin/env python3
"""One command for validated import, Android conversion, preview, and safe updates."""
import argparse
import contextlib
import hashlib
import io
import json
import math
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET

from export_contract import select_frames, validate_export
from import_plugin_data import import_export, publish_files

SCRIPT_DIR = Path(__file__).resolve().parent
MANIFEST = 'ownership_manifest.json'
REPORT = 'conversion_report.json'


def encoded(value):
    return (json.dumps(value, indent=2, ensure_ascii=False, sort_keys=True) + '\n').encode('utf-8')


def digest(payload):
    return hashlib.sha256(payload).hexdigest()


def frame_directory(node_id):
    """Stable safe frame folder; reject identity collisions rather than guessing."""
    clean = re.sub(r'[^a-z0-9_]', '_', node_id.lower())
    if not clean or not re.fullmatch(r'[a-z0-9_]+', clean):
        raise ValueError(f'Cannot create frame directory for node ID {node_id!r}')
    return 'frame_' + clean


class PipelineError(RuntimeError):
    def __init__(self, stage, error, report):
        super().__init__(f'{stage}: {error}')
        self.stage, self.report = stage, report


def _owned_path(root, name):
    if not isinstance(name, str) or not name or '\\' in name:
        raise ValueError(f'Invalid owned path: {name!r}')
    relative = Path(name)
    if relative.is_absolute() or '..' in relative.parts or relative.as_posix() != name:
        raise ValueError(f'Invalid owned path: {name!r}')
    path = root / relative
    if path.resolve() != path.absolute():
        raise ValueError(f'Owned path follows a symlink: {name}')
    return path


def prepare_publication(output, files, source, settings, replace_generated=False):
    """Check all collisions before touching published files; only retire owned files."""
    manifest_path = _owned_path(output, MANIFEST)
    old = {}
    if manifest_path.exists():
        if not manifest_path.is_file():
            raise ValueError(f'Ownership manifest is not a file: {manifest_path}')
        try:
            manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        except (ValueError, OSError) as error:
            raise ValueError(f'Cannot read ownership manifest: {error}') from error
        if not isinstance(manifest, dict) or manifest.get('schemaVersion') != 1 or manifest.get('generator') != 'figma-to-android' or not isinstance(manifest.get('files'), dict):
            raise ValueError('Unsupported or malformed ownership manifest; preserve it and choose a fresh output directory')
        old = manifest['files']
        for name, expected in old.items():
            path = _owned_path(output, name)
            if name == MANIFEST or not isinstance(expected, str) or not re.fullmatch(r'[0-9a-f]{64}', expected):
                raise ValueError(f'Invalid ownership entry: {name!r}')
            if path.exists() and not path.is_file():
                raise ValueError(f'Owned output is not a file: {path}')
            if (not path.exists() or digest(path.read_bytes()) != expected) and not replace_generated:
                raise ValueError(f'Generated file was modified or removed: {path}. Preserve your edit, use another output directory, or pass --replace-generated to replace owned files.')
    for name in files:
        path = _owned_path(output, name)
        if path.exists() and name not in old:
            raise ValueError(f'Unowned output already exists: {path}. Move it or choose another output directory; --replace-generated only applies to owned files.')
        if path.exists() and not path.is_file():
            raise ValueError(f'Output is not a file: {path}')
    manifest = {'schemaVersion': 1, 'generator': 'figma-to-android',
                'source': source, 'settings': settings,
                'files': {name: digest(payload) for name, payload in sorted(files.items())}}
    entries = [(_owned_path(output, name), None) for name in sorted(set(old) - set(files))]
    entries.extend((_owned_path(output, name), payload) for name, payload in sorted(files.items()))
    # Publishing the manifest last makes it the commit marker for the generated set.
    entries.append((manifest_path, encoded(manifest)))
    return entries, manifest


def _run_converter(data_path, stage, frame_id, settings):
    command = [sys.executable, str(SCRIPT_DIR/'convert_to_android.py'), str(data_path),
               '--output-dir', str(stage), '--node-id', frame_id,
               '--base-width', str(settings['base_width'])]
    for flag in ('include_statusbar', 'include_actionbar'):
        if settings[flag]:
            command.append('--' + flag.replace('_', '-'))
    for flag in ('font_map', 'component_map'):
        if settings[flag]:
            command.extend(['--' + flag.replace('_', '-'), settings[flag]])
    result = subprocess.run(command, capture_output=True, text=True)
    log = result.stdout + result.stderr
    if result.returncode:
        raise RuntimeError(f'Converter failed (exit {result.returncode}). {log.strip()}')
    return log


def _declared_host_drawables(component_map, layout_meta):
    """Tie caller declarations to actual mapped views and exact XML attributes."""
    declarations = {}
    namespaces = {'android': 'http://schemas.android.com/apk/res/android',
                  'app': 'http://schemas.android.com/apk/res-auto'}
    for decision in (layout_meta.get('component_mapping') or {}).get('components', []):
        node_id = decision['node_id']
        view_id = layout_meta['resource_mapping'][node_id]['view_id']
        for rule in component_map.get('components', []):
            if rule['match'] != decision['match'] or rule['androidClass'] != decision['android_class']:
                continue
            for attribute, resource in rule.get('attributes', {}).items():
                if not isinstance(resource, str) or not resource.startswith('@drawable/'):
                    continue
                prefix, name = attribute.split(':', 1)
                key = (view_id, decision['android_class'], '{' + namespaces[prefix] + '}' + name, resource)
                declarations[key] = {'node_id': node_id, 'view_id': view_id,
                                     'attribute': attribute, 'resource': resource,
                                     'status': 'pending_host_integration', 'supplied_by': 'host'}
    return declarations


def _resources(stage, component_map=None, layout_meta=None):
    resources = sorted(p.relative_to(stage).as_posix() for p in stage.rglob('*') if p.is_file())
    layouts = sorted((stage/'layout').glob('*.xml'))
    if len(layouts) != 1:
        raise ValueError(f'Expected exactly one newly generated layout, found {len(layouts)}')
    # XML parsing and reference checks catch incomplete converter output before publishing.
    available = {p.stem for folder in ('drawable', 'drawable-export', 'drawable-nodpi')
                 for p in (stage/folder).glob('*') if p.is_file()}
    declarations = _declared_host_drawables(component_map or {}, layout_meta or {})
    dependencies = {}
    android_id = '{http://schemas.android.com/apk/res/android}id'
    for path in stage.rglob('*.xml'):
        tree = ET.parse(path)
        for element in tree.iter():
            for attribute, value in element.attrib.items():
                if not value.startswith('@drawable/') or value.split('/', 1)[1] in available:
                    continue
                view_id = element.get(android_id, '').removeprefix('@+id/').removeprefix('@id/')
                key = (view_id, element.tag, attribute, value)
                # A host dependency can waive only its mapped layout attribute,
                # never a missing generated reference elsewhere in the resources.
                if path == layouts[0] and key in declarations:
                    dependencies[key] = declarations[key]
                else:
                    raise ValueError(f'{path.name}: unresolved drawable reference {value}')
    pending = sorted(dependencies.values(), key=lambda item: (item['node_id'], item['attribute'], item['resource']))
    return resources, layouts[0], pending


def convert_export(input_path, output_dir, base_width=360, node_id=None,
                   font_map=None, component_map=None, include_statusbar=False,
                   include_actionbar=False, no_preview=False, replace_generated=False):
    """Generate selected content and publish a complete, collision-free result.

    Full batches publish all or nothing. Failure receipts retain each frame's
    validation/generation status with published=False, including unrun frames.
    Explicit selections validate other frames only at the envelope boundary.
    """
    source_path, output = Path(input_path).resolve(), Path(output_dir).resolve()
    settings = {'base_width': base_width, 'font_map': str(Path(font_map).resolve()) if font_map else None,
                'component_map': str(Path(component_map).resolve()) if component_map else None,
                'include_statusbar': include_statusbar, 'include_actionbar': include_actionbar,
                'preview': not no_preview, 'node_id': node_id}
    report = {'schemaVersion': 1, 'status': 'running', 'stages': [], 'frames': [], 'warnings': [], 'ownership_manifest': MANIFEST, 'published': False, 'publication_policy': 'all-or-nothing'}
    current_stage = 'validation'
    def completed(stage, **extra):
        report['stages'].append(dict(stage=stage, status='success', **extra))
    try:
        if type(base_width) is not int or base_width <= 0:
            raise ValueError('--base-width must be a positive integer')
        source_bytes = source_path.read_bytes()
        data = json.loads(source_bytes)
        frames = select_frames(data, node_id)
        # An explicit batch means process all frames. Ambiguous old multi-root files
        # need a selection because their global image data has no frame envelope.
        if '_exportBatch' not in data and len(frames) > 1:
            raise ValueError('Multiple top-level frames found. Select one with --node-id or re-export as a frame batch.')
        folders = [frame_directory(fid) for fid, _ in frames]
        if len(set(folders)) != len(folders):
            raise ValueError('Frame node IDs collide after filename normalization')
        if source_path == output or source_path in output.parents:
            raise ValueError('Output directory must not be the input file')
        component_config = {}
        for key in ('font_map', 'component_map'):
            if settings[key]:
                path = Path(settings[key])
                mapping_bytes = path.read_bytes()
                mapping = json.loads(mapping_bytes)
                if key == 'component_map':
                    component_config = mapping
                settings[key + '_sha256'] = digest(mapping_bytes)
        completed(current_stage)
        report['frames'] = [
            {'node_id': frame_id, 'output': folders[index] if '_exportBatch' in data else '.',
             'status': 'not_run', 'published': False, 'warnings': []}
            for index, (frame_id, _) in enumerate(frames)]
        for (_, frame), frame_report in zip(frames, report['frames']):
            current_stage = f"validation:{frame_report['node_id']}"
            frame_report['status'] = 'running'
            validate_export(frame)
            frame_report['warnings'] = list(frame.get('_exportWarnings', []))
            frame_report['status'] = 'validated'
            completed(current_stage)
        with tempfile.TemporaryDirectory(prefix='figma-convert-') as temporary:
            staging = Path(temporary)
            for index, (frame_id, frame) in enumerate(frames):
                # Batch selections also retain stable per-frame paths.
                prefix = folders[index] if '_exportBatch' in data else ''
                stage = staging/prefix if prefix else staging
                stage.mkdir(parents=True, exist_ok=True)
                source = staging/f'.input-{index}.json'
                source.write_bytes(encoded(frame))
                frame_report = report['frames'][index]
                frame_report['status'] = 'running'
                current_stage = f'import:{frame_id}'
                result = import_export(source, stage/'figma_data.json', stage/'drawable-export', frame_id)
                completed(current_stage, extracted=result['extracted'])
                current_stage = f'conversion:{frame_id}'
                log = _run_converter(stage/'figma_data.json', stage, frame_id, settings)
                # Logs must be stable across staging directories and useful at the final location.
                log = log.replace(str(stage), str(output/prefix) if prefix else str(output))
                (stage/'conversion.log').write_text(log, encoding='utf-8')
                meta = json.loads((stage/'layout_meta.json').read_text(encoding='utf-8'))
                _, layout, dependencies = _resources(stage, component_config, meta)
                if dependencies:
                    frame_report['host_integration'] = {'status': 'pending', 'compile_status': 'not_run',
                                                        'resource_dependencies': dependencies}
                completed(current_stage)
                frame_report['warnings'].extend(line.strip() for line in log.splitlines() if 'Warning' in line)
                frame_report['node_mappings'] = meta.get('resource_mapping', {})
                if not no_preview:
                    current_stage = f'preview:{frame_id}'
                    from render_preview import render_layout
                    geometry = meta['frame']
                    width = round(geometry['width_dp'])
                    height = round((geometry['height_px'] - meta['content_top_px']) / geometry['scale'])
                    if width <= 0 or height <= 0 or not all(math.isfinite(x) for x in (width, height)):
                        raise ValueError('layout_meta.json has invalid preview dimensions')
                    with contextlib.redirect_stdout(io.StringIO()):
                        render_layout(str(layout), str(stage/'preview.png'), width, height, 2,
                                      str(stage/'drawable'), [str(stage/'drawable-export'), str(stage/'drawable-nodpi')])
                    preview_meta = stage/'preview.png.meta.json'
                    if preview_meta.exists():
                        preview_meta.write_text(preview_meta.read_text(encoding='utf-8').replace(str(stage), str(output/prefix) if prefix else str(output)), encoding='utf-8')
                    frame_report['preview'] = {'path': 'preview.png', 'width_dp': width, 'height_dp': height, 'scale': 2, 'renderer': 'Pillow approximation'}
                    if dependencies:
                        frame_report['preview']['limitations'] = ['Host drawable dependencies are not staged; their appearance is not verified.']
                    completed(current_stage)
                frame_report['warnings'].extend(item['message'] for item in meta.get('diagnostics', []) if isinstance(item, dict) and 'message' in item)
                diagnostics = stage/'conversion_diagnostics.json'
                if diagnostics.exists():
                    frame_report['diagnostics'] = json.loads(diagnostics.read_text(encoding='utf-8'))
                frame_report['resources'] = sorted(p.relative_to(stage).as_posix() for p in stage.rglob('*') if p.is_file())
                frame_report['layout'] = layout.relative_to(stage).as_posix()
                frame_report['status'] = 'generated'
                source.unlink()
            current_stage = 'publication'
            report['status'] = 'generated'
            report['published'] = True
            for frame_report in report['frames']:
                frame_report['published'] = True
            completed(current_stage)
            # No timestamps or temporary paths: identical input/settings yield identical bytes.
            files = {p.relative_to(staging).as_posix(): p.read_bytes() for p in staging.rglob('*') if p.is_file()}
            files[REPORT] = encoded(report)
            inputs = {source_path} | {Path(settings[key]) for key in ('font_map', 'component_map') if settings[key]}
            if inputs & {_owned_path(output, name) for name in files}:
                raise ValueError('Input path collides with a generated output')
            source_info = {'file': str(source_path), 'sha256': digest(source_bytes)}
            entries, _ = prepare_publication(output, files, source_info, settings, replace_generated)
            if inputs & {path for path, _ in entries}:
                raise ValueError('Input path collides with a generated or retired output')
            publish_files(entries)
            return report
    except (OSError, ValueError, TypeError, KeyError, ImportError, RuntimeError, ET.ParseError) as error:
        report['status'] = 'failed'
        report['published'] = False
        report['preserved_previous_output'] = 'recovery incomplete' not in str(error).lower()
        report['stages'] = [item for item in report['stages'] if item['stage'] != current_stage]
        report['stages'].append({'stage': current_stage, 'status': 'failed', 'error': str(error)})
        for frame in report['frames']:
            frame['published'] = False
            if frame['status'] == 'running':
                frame['status'] = 'failed'
        raise PipelineError(current_stage, error, report) from error


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', help='Plugin export JSON (single frame or batch)')
    parser.add_argument('--output-dir', default='output')
    parser.add_argument('--base-width', type=int, default=360)
    parser.add_argument('--node-id')
    parser.add_argument('--font-map')
    parser.add_argument('--component-map')
    parser.add_argument('--include-statusbar', action='store_true')
    parser.add_argument('--include-actionbar', action='store_true')
    parser.add_argument('--no-preview', action='store_true')
    parser.add_argument('--replace-generated', action='store_true', help='Replace externally modified manifest-owned files; never replace unowned files')
    args = parser.parse_args(argv)
    try:
        report = convert_export(args.input, args.output_dir, args.base_width, args.node_id,
                                args.font_map, args.component_map, args.include_statusbar,
                                args.include_actionbar, args.no_preview, args.replace_generated)
        print(json.dumps({'status': report['status'], 'frames': len(report['frames']),
                          'report': str(Path(args.output_dir).absolute()/REPORT)}, ensure_ascii=False))
        return 0
    except PipelineError as error:
        print(f'Conversion failed during {error.stage}: {error.__cause__}', file=sys.stderr)
        if error.report['preserved_previous_output']:
            print('Previous generated output was preserved. Correct the named input/dependency or choose a fresh output directory.', file=sys.stderr)
        else:
            print('Recovery is incomplete. Preserve the retained backup files listed in the error before retrying.', file=sys.stderr)
        if isinstance(error.__cause__, ImportError):
            print(f'Install dependencies with: {sys.executable} -m pip install -r {SCRIPT_DIR / "requirements.txt"}', file=sys.stderr)
        print(json.dumps(error.report, ensure_ascii=False), file=sys.stderr)
        return 2 if error.stage.startswith('validation') else 3 if error.stage.startswith('import:') else 4 if error.stage.startswith('conversion:') else 5 if error.stage.startswith('preview:') else 6


if __name__ == '__main__':
    raise SystemExit(main())
