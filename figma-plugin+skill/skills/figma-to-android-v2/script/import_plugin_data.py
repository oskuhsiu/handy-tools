#!/usr/bin/env python3
"""Import Figma plugin export JSON, extract images, and prepare data for convert_to_android.py."""

import os
import sys
import json
import base64
import argparse
import contextlib
import io
import hashlib
from pathlib import Path
import shutil
import tempfile

# Ensure figma_utils is importable regardless of CWD
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from figma_utils import (
    get_root_node,
    build_image_manifest,
)

from export_contract import validate_export, select_frames, asset_entries


def decode_png(value, label):
    """Validate the current embedded bytes before touching published artifacts."""
    from PIL import Image
    try:
        if not isinstance(value, str) or not value:
            raise ValueError('missing base64 data')
        raw = base64.b64decode(value, validate=True)
        with Image.open(io.BytesIO(raw)) as image:
            if image.format != 'PNG':
                raise ValueError('expected PNG')
            image.verify()
        with Image.open(io.BytesIO(raw)) as image:
            image.load()
        return raw
    except (OSError, ValueError, Image.DecompressionBombError) as error:
        raise ValueError(f'{label}: invalid embedded PNG ({error})') from error


def publish_files(entries):
    """Stage all files, then publish; roll back ordinary write/rename failures.

    A None payload removes one reserved artifact. Consumers must wait for a
    successful import; separate output locations cannot be atomically swapped
    as one filesystem operation. Concurrent imports need separate output paths.
    """
    staged, backups, changed = {}, {}, []
    temporary, retained = [], set()

    def temporary_file(parent):
        fd, name = tempfile.mkstemp(prefix='.figma-import-', dir=parent)
        os.close(fd)
        path = Path(name)
        temporary.append(path)
        return path

    try:
        for path, payload in entries:
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists():
                if not path.is_file():
                    raise ValueError(f'Output is not a file: {path}')
                backup = temporary_file(path.parent)
                shutil.copy2(path, backup)
                backups[path] = backup
            else:
                backups[path] = None
            if payload is not None:
                stage = temporary_file(path.parent)
                stage.write_bytes(payload)
                staged[path] = stage
        for path, payload in entries:
            if payload is None:
                path.unlink(missing_ok=True)
            else:
                os.replace(staged[path], path)
            changed.append(path)
    except Exception as error:
        recovery_errors = []
        for path in reversed(changed):
            backup = backups[path]
            try:
                if backup is None:
                    path.unlink(missing_ok=True)
                else:
                    os.replace(backup, path)
            except OSError as recovery_error:
                if backup is not None:
                    retained.add(backup)
                recovery_errors.append(f'{path}: {recovery_error}; backup={backup}')
        if recovery_errors:
            raise RuntimeError('Import failed; recovery incomplete: ' + '; '.join(recovery_errors)) from error
        raise
    finally:
        for path in temporary:
            if path not in retained:
                with contextlib.suppress(OSError):
                    path.unlink()


def import_export(input_path, output_path, image_dir, node_id=None):
    input_path, output_path, image_dir = (Path(p).resolve() for p in (input_path, output_path, image_dir))
    data = json.loads(input_path.read_text(encoding='utf-8'))
    validate_export(data, node_id)
    frames = select_frames(data, node_id)
    if len(frames) != 1:
        raise ValueError('Multiple frames found. Use --node-id for one frame, or convert.py to process the batch.')
    selected_id, data = frames[0]
    exported_images = data.pop('_exportedImages', {})
    screenshot = data.pop('_frameScreenshot', None)
    if not isinstance(exported_images, dict):
        raise ValueError('_exportedImages must be an object')
    _, root = get_root_node(data, selected_id)
    exports = asset_entries(data, root)
    missing = [f'{name} ({node["id"]})' for node, name in exports
               if not exported_images.get(node['id'])]
    if missing:
        raise ValueError('Missing required PNG assets: ' + ', '.join(missing) + '. Re-export the frame.')

    entries = []
    for node, name in exports:
        path = (image_dir / f'{name}.png').resolve()
        if path.parent != image_dir:
            raise ValueError(f'Invalid drawable name: {name}')
        raw = decode_png(exported_images[node['id']], f"Asset {node['id']} ({name})")
        if data.get('schemaVersion') == 1:
            from PIL import Image
            with Image.open(io.BytesIO(raw)) as image:
                meta = data['_assetManifest'][node['id']]
                if meta.get('sha256') is not None and meta['sha256'] != hashlib.sha256(raw).hexdigest():
                    raise ValueError(f"Asset {node['id']}: PNG sha256 disagrees with metadata. Re-export the frame.")
                if image.size != (meta['width'], meta['height']):
                    raise ValueError(f"Asset {node['id']}: PNG dimensions {image.size} disagree with metadata {(meta['width'], meta['height'])}. Re-export the frame.")
        entries.append((path, raw))
    screenshot_path = output_path.parent / 'figma_screenshot.png'
    entries.append((screenshot_path.resolve(), decode_png(screenshot, 'Frame screenshot') if screenshot is not None else None))
    manifest = build_image_manifest(exports)
    if data.get('schemaVersion') == 1:
        for (node, name), (_, raw) in zip(exports, entries):
            manifest[name].update(data['_assetManifest'][node['id']])
            manifest[name]['sha256'] = hashlib.sha256(raw).hexdigest()
    encoded = lambda value: (json.dumps(value, indent=2, ensure_ascii=False) + '\n').encode('utf-8')
    entries.append(((output_path.parent / 'image_manifest.json').resolve(), encoded(manifest)))
    # Publish node data last. A failed validation never replaces a usable export.
    entries.append((output_path, encoded(data)))
    destinations = [path for path, _ in entries]
    if len(set(destinations)) != len(destinations) or input_path in destinations:
        raise ValueError('Input and output artifact paths must be distinct')
    image_dir.mkdir(parents=True, exist_ok=True)
    publish_files(entries)
    return {'frame': root.get('name', 'Unknown'), 'extracted': len(exports),
            'output': str(output_path), 'screenshot': str(screenshot_path) if screenshot is not None else None}


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='Import Figma plugin export and prepare for Android conversion')
    parser.add_argument('input', help='Plugin-exported JSON file path')
    parser.add_argument('--node-id', help='Select a frame by source node ID')
    parser.add_argument('--output', default='output/figma_data.json',
                        help='Output figma_data.json path')
    parser.add_argument('--image-dir', default='output/drawable-export',
                        help='Directory to save extracted PNG images (raw export scale, not a specific density)')
    args = parser.parse_args(argv)
    try:
        result = import_export(args.input, args.output, args.image_dir, args.node_id)
        print(f"Frame: {result['frame']}; extracted {result['extracted']} required images")
        print(f"Saved node data to {result['output']}")
        print(f"Frame screenshot: {result['screenshot'] or 'not supplied'}")
        return 0
    except (OSError, ValueError, TypeError, KeyError, ImportError, RuntimeError) as error:
        print(f'Import failed: {error}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
