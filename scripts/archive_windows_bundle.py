"""Archive a tested staging tree while excluding initialization secrets/data."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import zipfile


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('stage', type=Path)
    parser.add_argument('archive', type=Path)
    args = parser.parse_args()
    root = args.stage.resolve()
    assert (root / 'runtime/python.exe').is_file()
    metadata = json.loads((root / 'BUILD.json').read_text(encoding='utf-8'))
    if metadata.get('edition') == 'developer':
        for required in ('sources/sub2api/backend/go.mod', 'sources/sub2api/frontend/package.json',
                         'DEVELOPER-AI-CN.md', 'SOURCE-PROVENANCE.json'):
            assert (root / required).is_file(), required
    if metadata.get('ixbrowser_included') is False:
        assert not (root / 'services/ixbrowser').exists()
        assert not (root / 'open-ixbrowser.cmd').exists()
    args.archive.parent.mkdir(parents=True, exist_ok=True)
    paths = []
    candidates = []
    for directory, dirs, files in os.walk(root):
        parent = Path(directory)
        dirs[:] = [name for name in dirs if name not in ('node_modules', '.git', '__pycache__', '.pytest_cache')
                   and not (parent == root and name in ('data', 'logs', 'build'))
                   and not (parent == root / 'services/sub2api' and name in ('data', 'logs'))]
        candidates.extend(parent / name for name in files)
    for path in candidates:
        rel = path.relative_to(root)
        if rel.parts[0] in ('data', 'logs') or '__pycache__' in rel.parts:
            continue
        if rel.parts[:3] in (('services', 'sub2api', 'data'), ('services', 'sub2api', 'logs')):
            continue
        if path.suffix.lower() in ('.pyc', '.pyo', '.log', '.env', '.tmp', '.tsbuildinfo'):
            continue
        if path.name.startswith('.env') and not path.name.endswith(('.example', '.sample')):
            continue
        if path.name == 'MANIFEST.sha256':
            continue
        paths.append((rel.as_posix(), path))
    config = dict(host='127.0.0.1', port=18110, ixbrowser_api='http://127.0.0.1:53200', accounts=[],
                  backend='gflow-cli', poll_timeout_seconds=1800, submission_timeout_seconds=180,
                  quota_refresh_interval_seconds=3600, profile_cooldown_seconds=180,
                  profile_cooldown_max_seconds=300, round_robin_bound_accounts=False)
    config_bytes = (json.dumps(config, indent=2) + '\n').encode('utf-8')
    manifest = [f'{hashlib.sha256(config_bytes).hexdigest()}  data/adapter.json']
    count = 0
    with zipfile.ZipFile(args.archive, 'x', compression=zipfile.ZIP_DEFLATED, compresslevel=5, allowZip64=True) as archive:
        archive.writestr('flow-windows/data/adapter.json', config_bytes)
        for rel, path in sorted(paths):
            manifest.append(f'{hashlib.file_digest(path.open("rb"), "sha256").hexdigest()}  {rel}')
            archive.write(path, 'flow-windows/' + rel)
            count += 1
            if count % 2500 == 0:
                print('PACKED', count, 'files', flush=True)
        archive.writestr('flow-windows/MANIFEST.sha256', '\n'.join(sorted(manifest)) + '\n')
    with zipfile.ZipFile(args.archive) as archive:
        assert archive.testzip() is None
        names = archive.namelist()
        assert all(not n.startswith('/') and '..' not in Path(n).parts for n in names)
        assert not any(n.endswith('.env') for n in names)
        assert json.loads(archive.read('flow-windows/data/adapter.json'))['accounts'] == []
        assert not any(n.startswith(('flow-windows/logs/', 'flow-windows/data/jobs/', 'flow-windows/data/postgres/', 'flow-windows/services/sub2api/logs/')) for n in names)
        assert not any('/node_modules/' in n or '/.git/' in n for n in names)
        if metadata.get('ixbrowser_included') is False:
            assert not any(n.startswith('flow-windows/services/ixbrowser/') for n in names)
    with args.archive.open('rb') as stream:
        digest = hashlib.file_digest(stream, 'sha256').hexdigest()
    args.archive.with_suffix('.zip.sha256').write_text(f'{digest}  {args.archive.name}\n', encoding='ascii')
    print('ARCHIVE_VERIFIED', args.archive.resolve(), flush=True)
    print('SIZE_MIB', round(args.archive.stat().st_size / 1048576, 1), flush=True)
    print('SHA256', digest, flush=True)


if __name__ == '__main__':
    main()
