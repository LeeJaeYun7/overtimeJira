import asyncio
import json

from harness import app as dashboard
from harness import owl_jira


def test_list_refresh_keeps_active_run_snapshot_and_fetches_new_tickets(monkeypatch, tmp_path):
    monkeypatch.setattr(dashboard, "ROOT", tmp_path)
    monkeypatch.setattr(dashboard, "_log", lambda message: None)
    monkeypatch.setattr(dashboard, "_jira_ticket_cache", [{"key": "OWL-12"}])
    monkeypatch.setattr(dashboard, "_jira_ticket_cache_initialized", True)
    monkeypatch.setattr(dashboard, "_jira_ticket_cache_refreshed_at", 0)
    snapshot = tmp_path / "workspace/OWL-12/ticket.json"
    snapshot.parent.mkdir(parents=True)
    original = '{"key":"OWL-12","description":"immutable run snapshot"}'
    snapshot.write_text(original)

    async def search(query, limit, *, include_details):
        assert include_details is False
        return [{"key": "OWL-12"}, {"key": "OWL-16"}]

    monkeypatch.setattr(owl_jira, "search_issues", search)
    asyncio.run(dashboard._refresh_jira_ticket_cache())

    assert [t["key"] for t in dashboard._jira_ticket_cache] == ["OWL-12", "OWL-16"]
    assert snapshot.read_text() == original
    assert not (tmp_path / "workspace/OWL-16/ticket.json").exists()


def test_failed_refresh_keeps_last_successful_list(monkeypatch):
    cached = [{"key": "OWL-12"}]
    monkeypatch.setattr(dashboard, "_jira_ticket_cache", cached)
    monkeypatch.setattr(dashboard, "_jira_ticket_cache_initialized", True)
    monkeypatch.setattr(dashboard, "_jira_ticket_cache_refreshed_at", 123)
    monkeypatch.setattr(dashboard, "_log", lambda message: None)

    async def fetch(**kwargs):
        raise owl_jira.OwlJiraStreamError("interrupted")

    monkeypatch.setattr(dashboard, "fetch_jira_tickets", fetch)
    asyncio.run(dashboard._refresh_jira_ticket_cache())
    assert dashboard._jira_ticket_cache is cached
    assert dashboard._jira_ticket_cache_refreshed_at == 123


def test_detail_request_loads_only_selected_issue_without_changing_snapshot(monkeypatch, tmp_path):
    monkeypatch.setenv("TICKET_SOURCE", "jira")
    monkeypatch.setattr(dashboard, "ROOT", tmp_path)
    monkeypatch.setattr(dashboard, "_jira_ticket_cache", [{"key": "OWL-16"}])
    monkeypatch.setattr(dashboard, "_jira_ticket_detail_tasks", {})
    ticket = {"key": "OWL-16", "description": "full details", "comments": ["example"]}
    calls = []

    async def read(key):
        calls.append(key)
        assert key == "OWL-16"
        return ticket

    monkeypatch.setattr(owl_jira, "get_issue", read)

    async def preview():
        assert (await dashboard.ticket_details("OWL-16")).status_code == 202
        assert (await dashboard.ticket_details("OWL-16")).status_code == 202
        await asyncio.sleep(0)
        assert await dashboard.ticket_details("OWL-16") == ticket
        assert await dashboard.ticket_details("OWL-16") == ticket

    asyncio.run(preview())
    assert calls == ["OWL-16"]
    assert not (tmp_path / "workspace").exists()
    assert asyncio.run(dashboard.ticket_details("OWL-99")).status_code == 404


def test_detail_failure_is_reported_as_unavailable(monkeypatch):
    monkeypatch.setenv("TICKET_SOURCE", "jira")
    monkeypatch.setattr(dashboard, "_jira_ticket_cache", [{"key": "OWL-16"}])
    monkeypatch.setattr(dashboard, "_jira_ticket_detail_tasks", {})
    monkeypatch.setattr(dashboard, "_log", lambda message: None)

    async def search(*args, **kwargs):
        raise owl_jira.OwlJiraStreamError("interrupted")

    monkeypatch.setattr(owl_jira, "get_issue", search)

    async def preview():
        assert (await dashboard.ticket_details("OWL-16")).status_code == 202
        await asyncio.sleep(0)
        assert (await dashboard.ticket_details("OWL-16")).status_code == 502

    asyncio.run(preview())


def test_local_ticket_details_still_use_the_snapshot(monkeypatch, tmp_path):
    monkeypatch.setenv("TICKET_SOURCE", "mock")
    monkeypatch.setattr(dashboard, "ROOT", tmp_path)
    snapshot = tmp_path / "workspace/OWL-1/ticket.json"
    snapshot.parent.mkdir(parents=True)
    ticket = {"key": "OWL-1", "description": "local details"}
    snapshot.write_text(json.dumps(ticket))
    assert asyncio.run(dashboard.ticket_details("OWL-1")) == ticket


def test_detail_key_cannot_inject_jql_or_a_snapshot_path(monkeypatch):
    monkeypatch.setenv("TICKET_SOURCE", "jira")
    for key in ('OWL-16" OR project = OWL', "../OWL-16", "*"):
        assert asyncio.run(dashboard.ticket_details(key)).status_code == 400
