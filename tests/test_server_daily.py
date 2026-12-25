"""Dashboard server handling for Daily app sync and preview."""

from types import SimpleNamespace

from fastapi.testclient import TestClient

from viwoods import server

ORIGIN = "http://127.0.0.1:8765"


class FakeDailyEngine:
    def __init__(self, skipped=None, incomplete=None, removed=None, summary="Daily summary text"):
        self.config = SimpleNamespace(token="t", notify_url="")
        self.client = SimpleNamespace(refresh_if_expiring=lambda: False)
        self.ocr = SimpleNamespace(hold_for_gpu=False)
        self.vault = SimpleNamespace(skipped_dates=set(skipped or []))
        self.incomplete = list(incomplete or [])
        self.removed = list(removed or [])
        self._summary = summary

    def sync_daily_app(self, force=False, progress_cb=None):
        if progress_cb:
            progress_cb(self._summary, 1.0)
        return 0

    def sync_all(self, force=False, progress_cb=None, app_types=None, confirm_deletions=False):
        if progress_cb:
            progress_cb(self._summary, 1.0)
        return {
            "total_synced": 0,
            "details": {},
            "skipped_dates": sorted(self.vault.skipped_dates),
            "incomplete": list(self.incomplete),
            "removed": list(self.removed),
            "held_back": [],
        }


def test_run_sync_task_daily_preserves_summary_and_reports_skipped_dates(monkeypatch):
    engine = FakeDailyEngine(
        skipped=["2026-12-19"],
        incomplete=["Daily app: 2026-12-20"],
        removed=[{"uuid": "daily:2026-12-18", "name": "Daily app: 2026-12-18", "folder": "Daily"}],
        summary="Daily sync completed! 0 entry/entries updated. 1 date(s) had no daily note.",
    )
    monkeypatch.setattr(server, "get_engine", lambda: engine)
    monkeypatch.setattr(server.health, "report_success", lambda *a, **kw: None)

    server._claim_sync_slot()
    server.run_sync_task("daily", force=False)

    assert server.sync_status["is_running"] is False
    assert server.sync_status["message"] == engine._summary
    assert server.sync_status["last_result"]["skipped_dates"] == ["2026-12-19"]
    assert server.sync_status["last_result"]["incomplete"] == ["Daily app: 2026-12-20"]
    assert len(server.sync_status["last_result"]["removed"]) == 1


def test_run_sync_task_all_preserves_summary_instead_of_completed(monkeypatch):
    summary = "Sync completed! 0 notes updated. 2 date(s) had no daily note."
    engine = FakeDailyEngine(skipped=["2026-12-18", "2026-12-19"], summary=summary)
    monkeypatch.setattr(server, "get_engine", lambda: engine)
    monkeypatch.setattr(server.health, "report_success", lambda *a, **kw: None)

    server._claim_sync_slot()
    server.run_sync_task("all", force=False)

    assert server.sync_status["message"] == summary


def test_preview_rejects_daily_entries_with_clear_400():
    client = TestClient(server.app, base_url=ORIGIN)
    response = client.get("/api/preview/daily:2026-12-19?app_type=daily")

    assert response.status_code == 400
    assert "daily notes" in response.json()["detail"].lower()


def test_config_api_saves_and_returns_daily_todo_list(tmp_path, monkeypatch):
    from viwoods import config as config_module

    monkeypatch.setattr(config_module, "CONFIG_PATH", tmp_path / "config.json")
    client = TestClient(server.app, base_url=ORIGIN)

    initial = client.get("/api/config")
    assert initial.status_code == 200
    assert initial.json()["config"]["daily_todo_list"] is False

    updated = client.post("/api/config", json={"daily_todo_list": True})
    assert updated.status_code == 200
    assert updated.json()["config"]["daily_todo_list"] is True

    fetched = client.get("/api/config")
    assert fetched.status_code == 200
    assert fetched.json()["config"]["daily_todo_list"] is True
