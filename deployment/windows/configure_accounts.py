"""Bind the new computer's IXBrowser profiles, without generating media."""
import asyncio
import json
import re
import secrets
from pathlib import Path

import requests
from playwright.async_api import async_playwright
from gflow_cli.api.transports.migrated_composer import MigratedComposer
from flow_adapter.sub2api import Sub2APIClient
from flow_adapter.ixbrowser import IXBrowserClient

ROOT = Path(__file__).resolve().parents[2]


def unwrap(response):
    if response.status_code == 423 and 'ADMIN_COMPLIANCE_ACK_REQUIRED' in response.text:
        raise RuntimeError('Log in to the Sub2API web admin and read/acknowledge its compliance document, then run this script again.')
    response.raise_for_status()
    return response.json()['data']


def group_ids(client, headers):
    listing = unwrap(requests.get(client.base_url + '/admin/groups', params={'page': 1, 'page_size': 100}, headers=headers, timeout=20))
    existing = {g['name']: g['id'] for g in listing['items']}
    for name, platform in [('flow', 'gemini'), ('universal', 'composite')]:
        if name not in existing:
            group = unwrap(requests.post(client.base_url + '/admin/groups', headers=headers,
                json={'name': name, 'platform': platform, 'rate_multiplier': 1,
                      'is_exclusive': False, 'subscription_type': 'standard',
                      'allow_image_generation': True}, timeout=20))
            existing[name] = group['id']
        else:
            # Sub2API uses this permission for video generation as well.
            unwrap(requests.put(f'{client.base_url}/admin/groups/{existing[name]}',
                headers=headers, json={'allow_image_generation': True}, timeout=20))
    return [existing['flow'], existing['universal']]


async def main():
    settings = json.loads((ROOT / 'data/deployment.json').read_text(encoding='utf-8'))
    client = Sub2APIClient(base_url=f"http://127.0.0.1:{settings['sub2api_port']}/api/v1")
    headers = {'Authorization': 'Bearer ' + client._token()}
    config_path = ROOT / 'data/adapter.json'
    config = json.loads(config_path.read_text(encoding='utf-8'))
    ix = IXBrowserClient(config['ixbrowser_api'])
    opened = ix._post('/api/v2/native-client-profile-opened-list').get('data') or []
    print('Open IXBrowser profile IDs:', ', '.join(str(p['profile_id']) for p in opened))
    selected = [int(p.strip()) for p in input('Profile IDs to add (comma separated): ').split(',') if p.strip()]
    if not selected:
        raise ValueError('Select at least one profile')
    groups = group_ids(client, headers)
    async with async_playwright() as pw:
        for profile_id in dict.fromkeys(selected):
            ep = ix.managed_opened(profile_id)
            if ep is None:
                raise ValueError(f'Open and log in to profile {profile_id} in IXBrowser first')
            browser = await pw.chromium.connect_over_cdp('http://' + ep.debugging_address)
            found = next((m.group(1) for context in browser.contexts for page in context.pages
                          if (m := re.search(r'https://flow\.google\.com/project/([a-zA-Z0-9-]+)', page.url))), None)
            project = found or input(f'Flow project ID for {profile_id}: ').strip()
            if not re.fullmatch(r'[a-zA-Z0-9-]{8,80}', project):
                raise ValueError('Invalid Flow project ID')
            page = await browser.contexts[0].new_page()
            try:
                await MigratedComposer().ensure_editor(page, project, timeout_s=30)
            finally:
                await page.close()
            account = next((a for a in config['accounts'] if a['profile_id'] == profile_id), None)
            if account is None:
                account = dict(profile_id=profile_id, name=f'Flow {profile_id}', token=secrets.token_urlsafe(32))
                config['accounts'].append(account)
            account.update(project_id=project, schedulable=True, backend='gflow-cli', quota_total=1050)
            body = {'name': account['name'], 'notes': f'Flow IXBrowser profile {profile_id}',
                    'platform': 'gemini', 'type': 'apikey',
                    'credentials': {
                        'api_key': account['token'],
                        'base_url': f"http://127.0.0.1:{settings['adapter_port']}",
                        'model_mapping': {
                            'omni': 'omni-flash',
                            'omni-flash': 'omni-flash',
                            'flow-omni': 'omni-flash',
                            'flow-omni-flash': 'omni-flash',
                            'omni-1.2-flash': 'omni-1.2-flash',
                            'omni-1.2': 'omni-1.2-flash',
                            'flow-omni-1.2': 'omni-1.2-flash',
                            'flow-omni-1.2-flash': 'omni-1.2-flash',
                        },
                    },
                    'extra': {'grok_media_eligible': True, 'quota_limit': 1050, 'quota_used': 0},
                    'concurrency': 1, 'priority': 10, 'rate_multiplier': 0, 'group_ids': groups}
            if account.get('sub2api_account_id'):
                account_id = account['sub2api_account_id']
                unwrap(requests.put(f'{client.base_url}/admin/accounts/{account_id}', json=body, headers=headers, timeout=20))
            else:
                body['confirm_mixed_channel_risk'] = True
                remote = unwrap(requests.post(client.base_url + '/admin/accounts', json=body, headers=headers, timeout=20))
                account_id = account['sub2api_account_id'] = remote['id']
            # Persist the binding before enabling the remote switch.
            config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding='utf-8')
            client.set_schedulable(account_id, True)
            print('Configured and login verified:', profile_id)
    print('Create your client API key in Sub2API and assign the flow group.')


if __name__ == '__main__':
    asyncio.run(main())
