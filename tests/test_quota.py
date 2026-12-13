from __future__ import annotations

from flow_adapter.quota import QuotaStore, _credits_from_payload
from flow_adapter.config import FLOW_QUOTA_TOTAL, load_config
import asyncio
import pytest


def test_migrated_credit_payload_requires_repeated_balance() -> None:
    assert _credits_from_payload([1002, 1, 2, 2, None, 1002]) == 1002
    assert _credits_from_payload([1002, 1, 2, 2, None, 999]) is None
    assert _credits_from_payload([True, 1, 2, 2, None, True]) is None


def test_quota_store_uses_fixed_total_and_persists(tmp_path) -> None:
    path = tmp_path / "quota.json"
    snapshot = QuotaStore(path).update(368077, 1050, 1002, "flow_rpc")
    assert snapshot.used == 48
    assert snapshot.usage_percent == 4.57
    assert QuotaStore(path).get(368077) == snapshot


def test_quota_store_clamps_remaining_to_total(tmp_path) -> None:
    snapshot = QuotaStore(tmp_path / "quota.json").update(1, 1050, 2000, "flow_rpc")
    assert snapshot.remaining == 1050
    assert snapshot.used == 0


def test_flow_total_is_fixed_at_1050() -> None:
    assert FLOW_QUOTA_TOTAL == 1050
    assert all(account.quota_total == 1050 for account in load_config().accounts)


@pytest.mark.parametrize('text,expected', [
    ('1,040 个 Google Flow 点数', 1040), ('724 AI credits', 724),
    ('1\u202f040 crédits', 1040), ('14 points', 14), ('0 points', 0),
    ('Loading...', None),
])
def test_account_panel_balance_text(text, expected):
    from flow_adapter.quota import _credits_from_ui_text
    assert _credits_from_ui_text(text) == expected


def test_balance_probe_uses_loaded_panel_when_legacy_rpc_is_absent(monkeypatch):
    from flow_adapter import quota as module
    class Page:
        closed = False
        def on(self, *args): pass
        async def goto(self, *args, **kwargs): pass
        async def reload(self, **kwargs): pytest.fail('unnecessary second navigation')
        async def close(self): self.closed = True
    page = Page()
    class Context:
        async def new_page(self): return page
    async def timeout(*args, **kwargs): raise TimeoutError()
    async def panel(target):
        assert target is page
        return 1040
    monkeypatch.setattr(module.asyncio, 'wait_for', timeout)
    monkeypatch.setattr(module, 'read_migrated_credit_ui', panel)
    assert asyncio.run(module.fetch_migrated_credits(Context(), 'project')) == 1040
    assert page.closed


def test_balance_probe_reuses_existing_project_tab_without_opening_new_page(monkeypatch):
    from flow_adapter import quota as module

    class ExistingPage:
        url = "https://flow.google.com/project/abc-123"
        closed = False

        def is_closed(self):
            return self.closed

        async def reload(self, **kwargs):
            pytest.fail("must not reload existing project tab")

    existing = ExistingPage()

    class Context:
        pages = [existing]

        async def new_page(self):
            pytest.fail("must not open a new tab when existing project tab has readable balance")

    async def panel(target):
        assert target is existing
        return 985

    monkeypatch.setattr(module, "read_migrated_credit_ui", panel)
    assert asyncio.run(module.fetch_migrated_credits(Context(), "abc-123")) == 985
    assert not existing.closed
