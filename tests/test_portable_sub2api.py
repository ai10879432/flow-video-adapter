from pathlib import Path

import flow_adapter.sub2api as sub2api


def test_explicit_deployment_environment(monkeypatch, tmp_path):
    env = tmp_path / 'private config' / 'app.env'
    monkeypatch.setenv('FLOW_SUB2API_ENV', str(env))
    monkeypatch.setenv('FLOW_SUB2API_BASE_URL', 'http://127.0.0.1:28080/api/v1/')
    client = sub2api.Sub2APIClient()
    assert client.env_path == env
    assert client.base_url == 'http://127.0.0.1:28080/api/v1'


def test_relocated_credentials_and_existing_sibling_layout(monkeypatch, tmp_path):
    root = tmp_path / 'flow portable'
    monkeypatch.setattr(sub2api, '__file__', str(root / 'flow_adapter/sub2api.py'))
    monkeypatch.delenv('FLOW_SUB2API_ENV', raising=False)
    assert sub2api.default_env_path() == tmp_path / 'sub2api/app.env'
    local = root / 'data/sub2api.env'
    local.parent.mkdir(parents=True)
    local.write_text('ADMIN_EMAIL=example@example.test')
    assert sub2api.default_env_path() == local


def test_caller_arguments_override_environment(monkeypatch):
    monkeypatch.setenv('FLOW_SUB2API_ENV', 'ignored.env')
    monkeypatch.setenv('FLOW_SUB2API_BASE_URL', 'http://ignored.test')
    client = sub2api.Sub2APIClient(Path('caller.env'), 'http://caller.test/')
    assert client.env_path == Path('caller.env')
    assert client.base_url == 'http://caller.test'
