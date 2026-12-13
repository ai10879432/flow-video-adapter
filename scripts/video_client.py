"""Submit once, resume polling by ID, and download through Sub2API."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import time

import requests


def check_response(response):
    if not response.ok:
        raise RuntimeError(f'HTTP {response.status_code}: {response.text[:2000]}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base-url', default='http://127.0.0.1:18080')
    parser.add_argument('--key-file', type=Path)
    choice = parser.add_mutually_exclusive_group(required=True)
    choice.add_argument('--prompt')
    choice.add_argument('--job', help='Resume an existing request without generating again')
    parser.add_argument('--output', type=Path, default=Path('client-output.mp4'))
    parser.add_argument('--timeout', type=int, default=2400)
    args = parser.parse_args()
    key = args.key_file.read_text(encoding='utf-8').strip() if args.key_file else os.environ['FLOW_API_KEY']
    session = requests.Session()
    session.headers['Authorization'] = 'Bearer ' + key
    base = args.base_url.rstrip('/') + '/v1/videos'
    job = args.job
    if not job:
        # Deliberately do not retry POST: an uncertain response may have created a task.
        response = session.post(base + '/generations', json={
            'model': 'flow-omni', 'prompt': args.prompt,
            'duration': 4, 'aspect_ratio': '16:9',
        }, timeout=90)
        check_response(response)
        payload = response.json()
        job = payload.get('request_id') or payload.get('id')
        if not job:
            raise RuntimeError('Submission returned no request ID: ' + str(payload))
        args.output.with_suffix('.request.json').write_text(json.dumps(payload, indent=2), encoding='utf-8')
    print('request_id:', job, flush=True)
    deadline = time.monotonic() + args.timeout
    while time.monotonic() < deadline:
        response = session.get(base + '/' + job, timeout=60)
        check_response(response)
        payload = response.json()
        status = payload.get('status')
        print('status:', status, 'progress:', payload.get('progress'), flush=True)
        if status in {'done', 'completed', 'succeeded'}:
            break
        if status in {'failed', 'cancelled', 'download_failed'}:
            raise RuntimeError(json.dumps(payload, ensure_ascii=False))
        time.sleep(10)
    else:
        raise TimeoutError('Resume with --job ' + job + '; do not submit again')
    temporary = args.output.with_suffix('.mp4.part')
    with session.get(base + '/' + job + '/content', stream=True, timeout=(15, 120)) as response:
        check_response(response)
        with temporary.open('wb') as target:
            for chunk in response.iter_content(1024 * 1024):
                target.write(chunk)
    with temporary.open('rb') as source:
        if b'ftyp' not in source.read(64):
            raise RuntimeError('Downloaded response is not an MP4')
    temporary.replace(args.output)
    print('saved:', args.output.resolve(), 'bytes:', args.output.stat().st_size)
    print('sha256:', hashlib.sha256(args.output.read_bytes()).hexdigest())


if __name__ == '__main__':
    main()
