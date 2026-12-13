import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from flow_adapter.gflow_compat import _install_agent_video_compat
from gflow_cli.api.transports import agent_only_composer as agent


@pytest.mark.parametrize('scenario', ['new', 'baseline', 'foreign', 'different_tile'])
def test_opaque_video_requires_new_tile_and_matching_project(monkeypatch, scenario):
    monkeypatch.setattr(agent.AgentOnlyComposer, '_ready_video', AsyncMock(return_value=None))
    monkeypatch.setattr(agent.AgentOnlyComposer, '_await_video', AsyncMock())
    monkeypatch.setattr(agent, 'download_video', AsyncMock())
    _install_agent_video_compat()
    project = 'https://flow.google.com/project/12345678'
    media = '5b92f93b-dff1-40a5-b613-84da724fc65e'
    head = {'video': '', 'img': 'https://flow.google.com/asb/new'}
    tile = SimpleNamespace(wait_for=AsyncMock(), dblclick=AsyncMock(),
                           evaluate=AsyncMock(return_value=head if scenario != 'different_tile' else {'video': '', 'img': 'other'}))
    probe = SimpleNamespace(url=(project if scenario != 'foreign' else project + '-foreign') + '/edit/' + media,
                            goto=AsyncMock(), wait_for_url=AsyncMock(), close=AsyncMock(),
                            locator=lambda _: SimpleNamespace(first=tile))
    context = SimpleNamespace(new_page=AsyncMock(return_value=probe))
    page = SimpleNamespace(url=project, context=context)
    result = asyncio.run(agent.AgentOnlyComposer()._ready_video(
        page, {'pending': 0, 'finished': [head]}, [], head['img'] if scenario == 'baseline' else None))
    assert (result.uuid if result else None) == (media if scenario == 'new' else None)
    assert context.new_page.await_count == (0 if scenario == 'baseline' else 1)
    if scenario != 'baseline':
        probe.close.assert_awaited_once()


def test_opaque_result_notifies_media_identity_before_download(monkeypatch):
    media = agent.TileMedia('exact-media-id', 'opaque-src')
    monkeypatch.setattr(agent.AgentOnlyComposer, '_ready_video', AsyncMock(return_value=None))
    monkeypatch.setattr(agent.AgentOnlyComposer, '_await_video', AsyncMock(return_value=[media]))
    monkeypatch.setattr(agent, 'download_video', AsyncMock())
    _install_agent_video_compat()
    callback = AsyncMock()
    result = asyncio.run(agent.AgentOnlyComposer()._await_video(None, None, 1, set(), None, callback))
    assert result == [media]
    callback.assert_awaited_once_with('exact-media-id')
