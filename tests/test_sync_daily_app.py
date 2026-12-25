"""
Daily app sync: pulls the Viwoods 'Daily' app's pages (type=1) and to-dos
(type=2) - a separate cloud resource from the Paper/Meeting/... folder tree -
into the matching daily note.
"""

from datetime import datetime, timedelta

import pytest

import viwoods.sync as sync_module
from viwoods.client import AuthError
from viwoods.ocr import OCRError
from viwoods.sync import SyncEngine
from viwoods.vault import VIWOODS_START

from conftest import DAILY_HEADING as HEADING


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    """Give each Daily test its own sync state, cache, and run lock."""
    monkeypatch.setattr(sync_module, "STATE_FILE", tmp_path / "sync_state.json")
    monkeypatch.setattr(sync_module, "LOCAL_CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(sync_module, "RUN_LOCK_FILE", tmp_path / "sync_run.lock")


class FakeClient:
    def __init__(
        self,
        notes=None,
        todos=None,
        note_error=None,
        todo_error=None,
        older_todos=None,
        older_todo_error=None,
    ):
        self._notes = notes or []
        self._todos = todos or []
        self._note_error = note_error
        self._todo_error = todo_error
        self._older_todos = older_todos
        self._older_todo_error = older_todo_error
        self.calls = []
        self.downloads = 0
        self.downloaded_urls = []

    def get_devices(self):
        return []

    def get_root_folders(self):
        return []

    def get_daily_list(self, start_date, end_date, app_type=1):
        self.calls.append((start_date, end_date, app_type))
        if app_type == 1 and self._note_error:
            raise self._note_error
        if app_type == 2:
            if self._older_todos is not None or self._older_todo_error is not None:
                todo_calls = sum(1 for _, _, t in self.calls if t == 2)
                if todo_calls >= 2:
                    if self._older_todo_error:
                        raise self._older_todo_error
                    return list(self._older_todos or [])
            if self._todo_error:
                raise self._todo_error
        return self._notes if app_type == 1 else self._todos

    def download_file(self, url, target_path):
        self.downloads += 1
        self.downloaded_urls.append(url)
        with open(target_path, "wb") as f:
            f.write(b"fake-png")
        return True


class FakeOCR:
    def __init__(self):
        self.calls = 0

    def transcribe(self, path, context_prompt="", force=False):
        self.calls += 1
        return "ocr text"

    def flush_cache(self):
        pass


def note_path(vault, date_str, month="September"):
    return vault.daily_dir / month / f"{date_str}.md"


def write_note(vault, date_str, month="September"):
    path = note_path(vault, date_str, month)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{HEADING}\n", encoding="utf-8")
    return path


def make_note_item(id_, date, url="", page_order=1, last_mod=1000, **overrides):
    item = {
        "id": id_, "date": date, "type": 1, "pageOrder": page_order,
        "content": "", "url": url, "isDelete": 0, "isFinish": 0,
        "lastModifiedTime": last_mod, "level": 0,
    }
    item.update(overrides)
    return item


def make_todo_item(
    id_, date, content, level=0, is_finish=0, last_mod=1000,
    url="", created_at=None, remark="", remark_url=""
):
    if created_at is None:
        created_at = f"2026-09-{id_:02d}" if isinstance(id_, int) else "2026-09-01T09:00:00Z"
    return {
        "id": id_, "date": date, "type": 2, "pageOrder": 0,
        "content": content, "url": url, "isDelete": 0, "isFinish": is_finish,
        "lastModifiedTime": last_mod, "level": level, "createdAt": created_at,
        "remark": remark, "remarkUrl": remark_url,
    }


def test_syncs_a_page_and_todos_into_the_daily_note(config, vault):
    date_str = "2026-09-05"
    write_note(vault, date_str)

    notes = [make_note_item(1, date_str, url="https://example.com/p.png")]
    todos = [
        make_todo_item(2, date_str, "Buy milk", level=0),
        make_todo_item(3, date_str, "Sub item", level=100, is_finish=1),
    ]
    ocr = FakeOCR()
    engine = SyncEngine(config, client=FakeClient(notes=notes, todos=todos), ocr=ocr, vault=vault)

    synced = engine.sync_daily_app(days_back=30)

    assert synced == 1
    assert ocr.calls == 1
    text = note_path(vault, date_str).read_text(encoding="utf-8")
    assert VIWOODS_START in text
    assert "%% viwoods:note daily-app %%" in text
    assert "ocr text" in text
    assert "- [ ] Buy milk" in text
    assert "- [x] Sub item" in text
    assert "  - [x] Sub item" not in text


def test_deleted_items_are_filtered_out(config, vault):
    date_str = "2026-09-05"
    write_note(vault, date_str)

    notes = [make_note_item(1, date_str, isDelete=1)]
    engine = SyncEngine(config, client=FakeClient(notes=notes), ocr=FakeOCR(), vault=vault)

    assert engine.sync_daily_app(days_back=30) == 0
    assert "viwoods:note daily-app" not in note_path(vault, date_str).read_text(encoding="utf-8")


def test_unmodified_entry_is_skipped_on_a_second_sync(config, vault):
    # A date not touched by any other test: the sync-state file lives under
    # the session-wide VIWOODS_DATA_DIR (see conftest), so it persists across
    # tests and a reused date would collide with another test's cached state.
    date_str = "2026-09-10"
    write_note(vault, date_str)

    todos = [make_todo_item(2, date_str, "Buy milk", last_mod=1000)]
    engine = SyncEngine(config, client=FakeClient(todos=todos), ocr=FakeOCR(), vault=vault)

    assert engine.sync_daily_app(days_back=30) == 1
    assert engine.sync_daily_app(days_back=30) == 0


def test_force_resyncs_even_when_unmodified(config, vault):
    date_str = "2026-09-11"
    write_note(vault, date_str)

    todos = [make_todo_item(2, date_str, "Buy milk", last_mod=1000)]
    engine = SyncEngine(config, client=FakeClient(todos=todos), ocr=FakeOCR(), vault=vault)

    assert engine.sync_daily_app(days_back=30) == 1
    assert engine.sync_daily_app(days_back=30, force=True) == 1


def test_create_missing_daily_notes_false_skips_absent_dates(config, vault):
    config.create_missing_daily_notes = False
    date_str = "2026-09-12"

    todos = [make_todo_item(2, date_str, "Buy milk")]
    engine = SyncEngine(config, client=FakeClient(todos=todos), ocr=FakeOCR(), vault=vault)

    assert engine.sync_daily_app(days_back=30) == 0
    assert not note_path(vault, date_str).exists()


def test_two_dates_are_kept_independent(config, vault):
    write_note(vault, "2026-09-13")
    write_note(vault, "2026-09-14")

    todos = [
        make_todo_item(1, "2026-09-13", "Task A"),
        make_todo_item(2, "2026-09-14", "Task B"),
    ]
    engine = SyncEngine(config, client=FakeClient(todos=todos), ocr=FakeOCR(), vault=vault)

    assert engine.sync_daily_app(days_back=30) == 2
    a = note_path(vault, "2026-09-13").read_text(encoding="utf-8")
    b = note_path(vault, "2026-09-14").read_text(encoding="utf-8")
    assert "Task A" in a and "Task B" not in a
    assert "Task B" in b and "Task A" not in b


def test_an_edited_daily_page_is_downloaded_and_transcribed_again(config, vault):
    date_str = "2026-09-15"
    write_note(vault, date_str)

    class EditableClient(FakeClient):
        ink = b"first draft"

        def download_file(self, url, target_path):
            with open(target_path, "wb") as f:
                f.write(self.ink)
            return True

    class EchoOCR(FakeOCR):
        def transcribe(self, path, context_prompt="", force=False):
            with open(path, "rb") as f:
                return f.read().decode()

    client = EditableClient(notes=[make_note_item(41, date_str, url="https://example.com/d.png")])
    engine = SyncEngine(config, client=client, ocr=EchoOCR(), vault=vault)
    assert engine.sync_daily_app(days_back=30) == 1

    client.ink = b"second draft"
    client._notes = [make_note_item(41, date_str, url="https://example.com/d.png", last_mod=2000)]
    assert engine.sync_daily_app(days_back=30) == 1

    text = note_path(vault, date_str).read_text(encoding="utf-8")
    assert "second draft" in text and "first draft" not in text


def test_unpadded_api_dates_find_the_padded_daily_note_and_are_recorded(config, vault):
    # The API sometimes sends 2026-08-4 for September 5th.
    path = write_note(vault, "2026-08-04", month="August")
    notes = [make_note_item(1, "2026-08-4", url="https://example.com/p.png")]
    ocr = FakeOCR()
    engine = SyncEngine(config, client=FakeClient(notes=notes), ocr=ocr, vault=vault)

    assert engine.sync_daily_app(days_back=30) == 1
    assert VIWOODS_START in path.read_text(encoding="utf-8")
    assert "daily:2026-08-04" in engine.state["notes"]

    # Recorded under the real date, so the next sync leaves it alone.
    assert engine.sync_daily_app(days_back=30) == 0
    assert ocr.calls == 1


def test_handwritten_todos_are_downloaded_and_transcribed(config, vault):
    date_str = "2026-09-16"
    write_note(vault, date_str)

    class TodoOCR(FakeOCR):
        def transcribe(self, path, context_prompt="", force=False):
            self.calls += 1
            return "- [ ] Call dentist\n"

    todos = [
        make_todo_item(1, date_str, "", url="https://example.com/todo.png"),
        make_todo_item(2, date_str, "Buy stamps"),
    ]
    ocr = TodoOCR()
    engine = SyncEngine(config, client=FakeClient(todos=todos), ocr=ocr, vault=vault)

    assert engine.sync_daily_app(days_back=30) == 1
    assert ocr.calls == 1
    text = note_path(vault, date_str).read_text(encoding="utf-8")
    assert "- [ ] Call dentist\n- [ ] Buy stamps" in text
    assert "- [ ] - [ ]" not in text


def test_failed_handwritten_todo_leaves_date_unrecorded_for_retry(config, vault):
    date_str = "2026-09-17"
    write_note(vault, date_str)

    class FlakyOCR(FakeOCR):
        fail = True

        def transcribe(self, path, context_prompt="", force=False):
            self.calls += 1
            if self.fail:
                raise OCRError("engine unavailable")
            return "Pick up parcel"

    todos = [
        make_todo_item(1, date_str, "", url="https://example.com/todo.png"),
        make_todo_item(2, date_str, "Send invoice"),
    ]
    ocr = FlakyOCR()
    engine = SyncEngine(config, client=FakeClient(todos=todos), ocr=ocr, vault=vault)

    assert engine.sync_daily_app(days_back=30) == 0
    assert f"daily:{date_str}" not in engine.state["notes"]
    assert f"Daily app: {date_str}" in engine.incomplete
    assert "- [ ] Send invoice" in note_path(vault, date_str).read_text(encoding="utf-8")

    ocr.fail = False
    engine.incomplete.clear()
    assert engine.sync_daily_app(days_back=30) == 1
    assert f"daily:{date_str}" in engine.state["notes"]
    text = note_path(vault, date_str).read_text(encoding="utf-8")
    assert "- [ ] Pick up parcel\n- [ ] Send invoice" in text


def test_todos_with_different_priority_levels_render_flat(config, vault):
    date_str = "2026-09-18"
    write_note(vault, date_str)

    todos = [
        make_todo_item("a1", date_str, "Important item", level=0, created_at="2026-09-18T08:00:00Z"),
        make_todo_item("a2", date_str, "Urgent item", level=1, created_at="2026-09-18T08:01:00Z"),
        make_todo_item("a3", date_str, "Normal item", level=2, created_at="2026-09-18T08:02:00Z"),
        make_todo_item("a4", date_str, "Default item", level=100, created_at="2026-09-18T08:03:00Z"),
    ]
    engine = SyncEngine(config, client=FakeClient(todos=todos), ocr=FakeOCR(), vault=vault)

    assert engine.sync_daily_app(days_back=30) == 1
    text = note_path(vault, date_str).read_text(encoding="utf-8")
    assert (
        "- [ ] Important item\n- [ ] Urgent item\n- [ ] Normal item\n- [ ] Default item"
        in text
    )


def test_todo_typed_and_handwritten_remarks_are_rendered_indented(config, vault):
    date_str = "2026-09-19"
    write_note(vault, date_str)

    class RemarkOCR(FakeOCR):
        def transcribe(self, path, context_prompt="", force=False):
            self.calls += 1
            return "Bring insurance card\nArrive 10 min early"

    todos = [
        make_todo_item(1, date_str, "Buy milk", remark="Whole milk\nOrganic if available"),
        make_todo_item(2, date_str, "Dentist", remark_url="https://example.com/remark.png"),
    ]
    ocr = RemarkOCR()
    engine = SyncEngine(config, client=FakeClient(todos=todos), ocr=ocr, vault=vault)

    assert engine.sync_daily_app(days_back=30) == 1
    assert ocr.calls == 1
    text = note_path(vault, date_str).read_text(encoding="utf-8")
    assert "- [ ] Buy milk\n  Whole milk\n  Organic if available" in text
    assert "- [ ] Dentist\n  Bring insurance card\n  Arrive 10 min early" in text


def test_failed_todo_remark_ocr_leaves_date_unrecorded_for_retry(config, vault):
    date_str = "2026-09-20"
    write_note(vault, date_str)

    class FlakyRemarkOCR(FakeOCR):
        fail = True

        def transcribe(self, path, context_prompt="", force=False):
            self.calls += 1
            if self.fail:
                raise OCRError("temporarily down")
            return "Ask about receipt"

    todos = [make_todo_item(1, date_str, "Pay bill", remark_url="https://example.com/r.png")]
    ocr = FlakyRemarkOCR()
    engine = SyncEngine(config, client=FakeClient(todos=todos), ocr=ocr, vault=vault)

    assert engine.sync_daily_app(days_back=30) == 0
    assert f"daily:{date_str}" not in engine.state["notes"]
    assert f"Daily app: {date_str}" in engine.incomplete

    ocr.fail = False
    assert engine.sync_daily_app(days_back=30) == 1
    assert f"daily:{date_str}" in engine.state["notes"]
    assert "- [ ] Pay bill\n  Ask about receipt" in note_path(vault, date_str).read_text(encoding="utf-8")


def test_deleting_one_todo_resyncs_and_removes_it(config, vault):
    date_str = "2026-09-21"
    write_note(vault, date_str)
    client = FakeClient(todos=[
        make_todo_item(1, date_str, "Keep me", last_mod=1000),
        make_todo_item(2, date_str, "Delete me", last_mod=1000),
    ])
    engine = SyncEngine(config, client=client, ocr=FakeOCR(), vault=vault)
    assert engine.sync_daily_app(days_back=30) == 1

    # Same lastModifiedTime, one item removed.
    client._todos = [make_todo_item(1, date_str, "Keep me", last_mod=1000)]
    assert engine.sync_daily_app(days_back=30) == 1
    text = note_path(vault, date_str).read_text(encoding="utf-8")
    assert "Keep me" in text
    assert "Delete me" not in text


def test_checking_off_todo_without_bumping_last_modified_resyncs(config, vault):
    date_str = "2026-09-22"
    write_note(vault, date_str)
    client = FakeClient(todos=[make_todo_item(1, date_str, "Call Mom", is_finish=0, last_mod=1000)])
    engine = SyncEngine(config, client=client, ocr=FakeOCR(), vault=vault)
    assert engine.sync_daily_app(days_back=30) == 1
    assert "- [ ] Call Mom" in note_path(vault, date_str).read_text(encoding="utf-8")

    client._todos = [make_todo_item(1, date_str, "Call Mom", is_finish=1, last_mod=1000)]
    assert engine.sync_daily_app(days_back=30) == 1
    assert "- [x] Call Mom" in note_path(vault, date_str).read_text(encoding="utf-8")


def test_deleting_all_items_on_date_removes_only_that_days_daily_app_block(config, vault):
    today = datetime.now().strftime("%Y-%m-%d")
    month = datetime.now().strftime("%B")
    old_date = (datetime.now() - timedelta(days=90)).strftime("%Y-%m-%d")
    old_month = (datetime.now() - timedelta(days=90)).strftime("%B")

    today_note = write_note(vault, today, month=month)
    old_note = write_note(vault, old_date, month=old_month)
    # Add a sibling notebook block on today's note to verify it is preserved.
    vault.sync_daily_journal(today, [{"pageNo": 1, "transcript": "Journal prose"}], note_uuid="nb-1")

    client = FakeClient(
        notes=[make_note_item("p-today", today, url="https://example.com/today.png")],
        todos=[make_todo_item(1, today, "Gone soon")],
    )
    engine = SyncEngine(config, client=client, ocr=FakeOCR(), vault=vault)
    assert engine.sync_daily_app(days_back=30) == 1
    assert list(vault.attachments_dir.glob("*p-today*"))

    # Seed an older synced Daily entry outside the 30-day window.
    vault.sync_daily_journal(old_date, [{"pageNo": 1, "transcript": "Old daily"}], note_uuid="daily-app")
    engine.state["notes"][f"daily:{old_date}"] = {
        "name": f"Daily app: {old_date}", "app_type": "daily", "last_modified": 1000,
    }
    engine._dirty_notes.add(f"daily:{old_date}")
    engine._save_state()

    # Now today's Daily entries are completely gone.
    client._notes = []
    client._todos = []
    assert engine.sync_daily_app(days_back=30) == 0

    today_text = today_note.read_text(encoding="utf-8")
    assert "daily-app" not in today_text
    assert "Gone soon" not in today_text
    assert "Journal prose" in today_text
    assert f"daily:{today}" not in engine.state["notes"]
    assert list(vault.attachments_dir.glob("*p-today*")) == []
    assert [r["uuid"] for r in engine.removed] == [f"daily:{today}"]

    # Old entry outside the window is untouched.
    assert "Old daily" in old_note.read_text(encoding="utf-8")
    assert f"daily:{old_date}" in engine.state["notes"]


def test_deleting_all_items_respects_remove_deleted_notebooks_false(config, vault):
    config.remove_deleted_notebooks = False
    today = datetime.now().strftime("%Y-%m-%d")
    month = datetime.now().strftime("%B")
    path = write_note(vault, today, month=month)

    client = FakeClient(todos=[make_todo_item(1, today, "Keep around")])
    engine = SyncEngine(config, client=client, ocr=FakeOCR(), vault=vault)
    assert engine.sync_daily_app(days_back=30) == 1

    client._todos = []
    engine.sync_daily_app(days_back=30)

    assert "Keep around" in path.read_text(encoding="utf-8")
    assert f"daily:{today}" in engine.state["notes"]
    assert engine.removed == []


def test_deleting_all_items_skipped_when_api_call_fails(config, vault):
    today = datetime.now().strftime("%Y-%m-%d")
    month = datetime.now().strftime("%B")
    path = write_note(vault, today, month=month)

    client = FakeClient(todos=[make_todo_item(1, today, "Keep on outage")])
    engine = SyncEngine(config, client=client, ocr=FakeOCR(), vault=vault)
    assert engine.sync_daily_app(days_back=30) == 1

    client._todos = []
    client._todo_error = RuntimeError("timeout")
    engine.sync_daily_app(days_back=30)

    assert "Keep on outage" in path.read_text(encoding="utf-8")
    assert f"daily:{today}" in engine.state["notes"]
    assert any("fetch failed" in msg for msg in engine.incomplete)


def test_auth_error_in_daily_fetch_is_reraised(config, vault):
    client = FakeClient(note_error=AuthError("token expired"))
    engine = SyncEngine(config, client=client, ocr=FakeOCR(), vault=vault)

    with pytest.raises(AuthError):
        engine.sync_daily_app(days_back=30)


def test_missing_daily_note_skips_before_downloading_or_ocr(config, vault):
    config.create_missing_daily_notes = False
    date_str = "2026-09-23"
    client = FakeClient(notes=[make_note_item("skip-id", date_str, url="https://example.com/p.png")])
    ocr = FakeOCR()
    engine = SyncEngine(config, client=client, ocr=ocr, vault=vault)

    assert engine.sync_daily_app(days_back=30) == 0
    assert client.downloads == 0
    assert ocr.calls == 0
    assert not vault.attachments_dir.exists()
    assert vault.skipped_dates == {date_str}


def test_daily_query_end_date_includes_tomorrow(config, vault):
    client = FakeClient()
    engine = SyncEngine(config, client=client, ocr=FakeOCR(), vault=vault)
    expected_end = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")

    engine.sync_daily_app(days_back=7)

    assert len(client.calls) == 2
    assert all(end == expected_end for _, end, _ in client.calls)


def test_zero_based_page_order_produces_distinct_pages_and_attachments(config, vault):
    date_str = "2026-09-24"
    write_note(vault, date_str)
    client = FakeClient(notes=[
        make_note_item("pg-a", date_str, url="https://example.com/0.png", page_order=0),
        make_note_item("pg-b", date_str, url="https://example.com/1.png", page_order=1),
    ])
    engine = SyncEngine(config, client=client, ocr=FakeOCR(), vault=vault)

    assert engine.sync_daily_app(days_back=30) == 1
    files = sorted(p.name for p in vault.attachments_dir.iterdir())
    assert len(files) == 2
    assert any("_p1.png" in f for f in files)
    assert any("_p2.png" in f for f in files)


def test_date_formats_normalize_cleanly(config, vault):
    write_note(vault, "2026-10-01", month="October")
    write_note(vault, "2026-10-02", month="October")
    write_note(vault, "2026-10-03", month="October")
    todos = [
        make_todo_item(1, "2026-10-1", "Unpadded"),
        make_todo_item(2, "2026/10/2", "Slashes"),
        make_todo_item(3, "2026-10-03 00:00:00", "Timestamp"),
    ]
    engine = SyncEngine(config, client=FakeClient(todos=todos), ocr=FakeOCR(), vault=vault)

    assert engine.sync_daily_app(days_back=30) == 3
    assert "Unpadded" in note_path(vault, "2026-10-01", "October").read_text(encoding="utf-8")
    assert "Slashes" in note_path(vault, "2026-10-02", "October").read_text(encoding="utf-8")
    assert "Timestamp" in note_path(vault, "2026-10-03", "October").read_text(encoding="utf-8")


def test_dry_run_plans_updates_deletions_and_skipped_dates_without_writing(config, vault):
    today = datetime.now().strftime("%Y-%m-%d")
    month = datetime.now().strftime("%B")
    missing_date = "2026-09-25"
    deleted_date = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")

    write_note(vault, today, month=month)
    client = FakeClient(
        notes=[make_note_item("dry-1", today, url="https://example.com/p.png")],
        todos=[make_todo_item(1, missing_date, "No note")],
    )
    ocr = FakeOCR()
    engine = SyncEngine(config, client=client, ocr=ocr, vault=vault)
    engine.state["notes"][f"daily:{deleted_date}"] = {
        "name": f"Daily app: {deleted_date}", "app_type": "daily", "last_modified": 1000,
    }
    engine._dirty_notes.add(f"daily:{deleted_date}")
    engine._save_state()

    messages = []
    synced = engine.sync_daily_app(days_back=30, dry_run=True, progress_cb=lambda m, p: messages.append((m, p)))

    assert synced == 0
    assert client.downloads == 0
    assert ocr.calls == 0
    assert vault.skipped_dates == {missing_date}
    assert sorted((p["uuid"], p["reason"]) for p in engine.planned) == sorted([
        (f"daily:{today}", "new"),
        (f"daily:{deleted_date}", "deleted"),
    ])
    final_msgs = [msg for msg, pct in messages if pct == 1.0]
    assert len(final_msgs) == 1
    assert "1 entry/entries would be updated" in final_msgs[0]
    assert "1 deleted on the device, would be removed from the vault" in final_msgs[0]
    assert "no daily note" in final_msgs[0].lower()
    assert f"daily:{deleted_date}" in engine.state["notes"]


# --- Consolidated open To-dos.md note (daily_todo_list) --------------------

def todo_list_path(vault):
    return vault.mirror_dir / "To-dos.md"


def test_daily_todo_list_off_by_default_writes_nothing(config, vault):
    assert config.daily_todo_list is False
    date_str = "2026-12-10"
    write_note(vault, date_str, month="December")
    client = FakeClient(todos=[make_todo_item(1, date_str, "Open task")])
    engine = SyncEngine(config, client=client, ocr=FakeOCR(), vault=vault)

    engine.sync_daily_app(days_back=30)

    assert not todo_list_path(vault).exists()
    assert len(client.calls) == 2


def test_daily_todo_list_groups_oldest_first_with_remarks_and_keeps_daily_notes(config, vault):
    config.daily_todo_list = True
    write_note(vault, "2026-12-10", month="December")
    write_note(vault, "2026-12-12", month="December")

    class RemarkOCR(FakeOCR):
        def transcribe(self, path, context_prompt="", force=False):
            self.calls += 1
            return "Bring insurance card\nArrive early"

    todos = [
        make_todo_item(2, "2026-12-12", "Newer open task", remark="Note line 1\nNote line 2"),
        make_todo_item(3, "2026-12-12", "Already done", is_finish=1),
        make_todo_item(4, "2026-12-10", "Deleted item"),
        make_todo_item(1, "2026-12-10", "Older open task", remark_url="https://example.com/r1.png"),
    ]
    todos[2]["isDelete"] = 1

    engine = SyncEngine(config, client=FakeClient(todos=todos), ocr=RemarkOCR(), vault=vault)
    engine.sync_daily_app(days_back=30)

    content = todo_list_path(vault).read_text(encoding="utf-8")
    assert 'inkbridge_note: "daily-todo-list"' in content
    assert "resource_id:" not in content
    assert "overwritten on each sync" in content.lower()
    assert "tablet" in content.lower()
    assert "Already done" not in content
    assert "Deleted item" not in content
    assert "- [x]" not in content

    older_pos = content.index("## 2026-12-10")
    newer_pos = content.index("## 2026-12-12")
    assert older_pos < newer_pos
    assert "- [ ] Older open task\n  Bring insurance card\n  Arrive early" in content
    assert "- [ ] Newer open task\n  Note line 1\n  Note line 2" in content

    # Per-day daily notes stay exactly as before (including checked-off items).
    daily_12 = note_path(vault, "2026-12-12", month="December").read_text(encoding="utf-8")
    assert "- [ ] Newer open task" in daily_12
    assert "- [x] Already done" in daily_12


def test_daily_todo_list_keeps_unchanged_dates(config, vault):
    config.daily_todo_list = True
    date_str = "2026-12-11"
    write_note(vault, date_str, month="December")
    client = FakeClient(todos=[make_todo_item(1, date_str, "Still open", last_mod=1000)])
    engine = SyncEngine(config, client=client, ocr=FakeOCR(), vault=vault)

    assert engine.sync_daily_app(days_back=30) == 1
    assert "- [ ] Still open" in todo_list_path(vault).read_text(encoding="utf-8")

    # Second sync skips the unchanged daily note, yet keeps the open item in To-dos.md.
    assert engine.sync_daily_app(days_back=30) == 0
    content = todo_list_path(vault).read_text(encoding="utf-8")
    assert "## 2026-12-11" in content
    assert "- [ ] Still open" in content


def test_daily_todo_list_includes_date_with_no_daily_note(config, vault):
    config.daily_todo_list = True
    config.create_missing_daily_notes = False
    date_str = "2026-12-13"

    client = FakeClient(todos=[make_todo_item(1, date_str, "Task without daily note")])
    engine = SyncEngine(config, client=client, ocr=FakeOCR(), vault=vault)

    assert engine.sync_daily_app(days_back=30) == 0
    assert not note_path(vault, date_str, month="December").exists()
    content = todo_list_path(vault).read_text(encoding="utf-8")
    assert "## 2026-12-13" in content
    assert "- [ ] Task without daily note" in content


def test_daily_todo_list_removes_finished_or_deleted_and_shows_empty_message(config, vault):
    config.daily_todo_list = True
    date_str = "2026-12-14"
    write_note(vault, date_str, month="December")
    client = FakeClient(todos=[
        make_todo_item(1, date_str, "Finish me"),
        make_todo_item(2, date_str, "Delete me"),
    ])
    engine = SyncEngine(config, client=client, ocr=FakeOCR(), vault=vault)
    engine.sync_daily_app(days_back=30)
    assert "Finish me" in todo_list_path(vault).read_text(encoding="utf-8")
    assert "Delete me" in todo_list_path(vault).read_text(encoding="utf-8")

    # Finish one and delete the other.
    deleted = make_todo_item(2, date_str, "Delete me")
    deleted["isDelete"] = 1
    client._todos = [
        make_todo_item(1, date_str, "Finish me", is_finish=1),
        deleted,
    ]
    engine.sync_daily_app(days_back=30)

    content = todo_list_path(vault).read_text(encoding="utf-8")
    assert "Finish me" not in content
    assert "Delete me" not in content
    assert "No open to-dos" in content


def test_daily_todo_list_keeps_existing_note_on_fetch_failure(config, vault):
    config.daily_todo_list = True
    date_str = "2026-12-15"
    write_note(vault, date_str, month="December")
    client = FakeClient(todos=[make_todo_item(1, date_str, "Keep me safe")])
    engine = SyncEngine(config, client=client, ocr=FakeOCR(), vault=vault)
    engine.sync_daily_app(days_back=30)
    original = todo_list_path(vault).read_text(encoding="utf-8")

    # Failure on the main app_type=2 fetch.
    client._todos = []
    client._todo_error = RuntimeError("cloud outage")
    engine.incomplete.clear()
    engine.sync_daily_app(days_back=30)
    assert todo_list_path(vault).read_text(encoding="utf-8") == original
    assert any("fetch failed" in msg for msg in engine.incomplete)

    # Failure on the older lookback app_type=2 fetch.
    client._todo_error = None
    client._older_todo_error = RuntimeError("lookback timeout")
    engine.incomplete.clear()
    engine.sync_daily_app(days_back=30)
    assert todo_list_path(vault).read_text(encoding="utf-8") == original
    assert any("fetch failed" in msg for msg in engine.incomplete)


def test_daily_todo_list_keeps_unreadable_handwritten_todo_and_retries(config, vault):
    config.daily_todo_list = True
    date_str = "2026-12-16"
    write_note(vault, date_str, month="December")

    class FlakyDownloadClient(FakeClient):
        fail_url = "https://example.com/fail-dl.png"

        def download_file(self, url, target_path):
            if url == self.fail_url:
                raise RuntimeError("download failed")
            return super().download_file(url, target_path)

    class FlakyTodoOCR(FakeOCR):
        fail = True

        def transcribe(self, path, context_prompt="", force=False):
            self.calls += 1
            if self.fail:
                raise OCRError("ocr down")
            return "Transcribed task"

    client = FlakyDownloadClient(todos=[
        make_todo_item(1, date_str, "", url="https://example.com/fail-dl.png"),
        make_todo_item(2, date_str, "", url="https://example.com/fail-ocr.png"),
        make_todo_item(3, date_str, "Plain task", remark_url="https://example.com/remark.png"),
    ])
    ocr = FlakyTodoOCR()
    engine = SyncEngine(config, client=client, ocr=ocr, vault=vault)

    engine.sync_daily_app(days_back=30)
    content = todo_list_path(vault).read_text(encoding="utf-8")
    assert "could not be read" in content.lower()
    assert "- [ ] *(Handwritten to-do — could not be read on last sync)*" in content
    assert "- [ ] Plain task\n  *(Handwritten remark — could not be read on last sync)*" in content
    assert any("could not be read" in msg.lower() for msg in engine.incomplete)

    # Next sync succeeds after errors clear (failures were not cached).
    client.fail_url = None
    ocr.fail = False
    engine.incomplete.clear()
    engine.sync_daily_app(days_back=30)
    content = todo_list_path(vault).read_text(encoding="utf-8")
    assert "could not be read" not in content.lower()
    assert content.count("- [ ] Transcribed task") == 2
    assert "- [ ] Plain task\n  Transcribed task" in content


def test_daily_todo_list_caches_unchanged_handwritten_items_and_dedups_per_run(config, vault):
    config.daily_todo_list = True
    date_str = "2026-12-17"
    write_note(vault, date_str, month="December")

    class TaskOCR(FakeOCR):
        def transcribe(self, path, context_prompt="", force=False):
            self.calls += 1
            return "Handwritten task" if "to-do item" in context_prompt else "Handwritten remark"

    client = FakeClient(todos=[
        make_todo_item(
            1, date_str, "",
            url="https://example.com/hw.png",
            remark_url="https://example.com/hwr.png",
            last_mod=1000,
        ),
    ])
    ocr = TaskOCR()
    engine = SyncEngine(config, client=client, ocr=ocr, vault=vault)

    # First sync: downloads & OCRs both once (shared between daily note and To-dos.md).
    engine.sync_daily_app(days_back=30)
    assert client.downloads == 2
    assert ocr.calls == 2

    # Second sync with unchanged item: zero downloads and zero OCR calls.
    engine.sync_daily_app(days_back=30)
    assert client.downloads == 2
    assert ocr.calls == 2

    # When force=True, each image is still only downloaded/OCR'd once in that run.
    engine.sync_daily_app(days_back=30, force=True)
    assert client.downloads == 4
    assert ocr.calls == 4

    # When lastModifiedTime bumps, item is re-downloaded and re-transcribed.
    client._todos = [
        make_todo_item(
            1, date_str, "",
            url="https://example.com/hw.png",
            remark_url="https://example.com/hwr.png",
            last_mod=2000,
        ),
    ]
    engine.sync_daily_app(days_back=30)
    assert client.downloads == 6
    assert ocr.calls == 6


def test_daily_todo_list_dry_run_writes_nothing(config, vault):
    config.daily_todo_list = True
    date_str = "2026-12-18"
    client = FakeClient(todos=[
        make_todo_item(1, date_str, "", url="https://example.com/hw.png"),
    ])
    ocr = FakeOCR()
    engine = SyncEngine(config, client=client, ocr=ocr, vault=vault)

    engine.sync_daily_app(days_back=30, dry_run=True)

    assert not todo_list_path(vault).exists()
    assert client.downloads == 0
    assert ocr.calls == 0
    assert "daily_todos" not in engine.state or engine.state["daily_todos"] == {}
    assert any(p["uuid"] == "daily-todo-list" for p in engine.planned)

    # Also leaves an existing managed To-dos.md untouched.
    engine.sync_daily_app(days_back=30)
    before = todo_list_path(vault).read_text(encoding="utf-8")
    client._todos = [make_todo_item(2, date_str, "Different task")]
    engine.sync_daily_app(days_back=30, dry_run=True)
    assert todo_list_path(vault).read_text(encoding="utf-8") == before


def test_daily_todo_list_never_overwrites_user_created_file(config, vault):
    config.daily_todo_list = True
    target = todo_list_path(vault)
    target.parent.mkdir(parents=True, exist_ok=True)
    user_text = "# My personal to-do list\n\n- [ ] Keep this untouched\n"
    target.write_text(user_text, encoding="utf-8")

    client = FakeClient(todos=[make_todo_item(1, "2026-12-19", "Tablet task")])
    engine = SyncEngine(config, client=client, ocr=FakeOCR(), vault=vault)
    engine.sync_daily_app(days_back=30)

    assert target.read_text(encoding="utf-8") == user_text
    assert any("To-dos.md" in msg for msg in engine.incomplete)


def test_daily_todo_list_fetches_older_open_todos_and_tracks_oldest_open_date(config, vault):
    config.daily_todo_list = True
    recent_date = (datetime.now() - timedelta(days=2)).strftime("%Y-%m-%d")
    old_90 = (datetime.now() - timedelta(days=90)).strftime("%Y-%m-%d")

    client = FakeClient(
        todos=[make_todo_item(1, recent_date, "Recent task")],
        older_todos=[make_todo_item(2, old_90, "Older open task")],
    )
    engine = SyncEngine(config, client=client, ocr=FakeOCR(), vault=vault)
    engine.sync_daily_app(days_back=30)

    content = todo_list_path(vault).read_text(encoding="utf-8")
    assert f"## {old_90}" in content
    assert "- [ ] Older open task" in content
    assert f"## {recent_date}" in content
    assert "- [ ] Recent task" in content
    assert content.index(f"## {old_90}") < content.index(f"## {recent_date}")
    assert engine.state["oldest_open_todo_date"] == old_90
    assert old_90 not in vault.skipped_dates

    # Verify a recorded oldest_open_todo_date older than 365 days extends the next query.
    ancient_date = (datetime.now() - timedelta(days=500)).strftime("%Y-%m-%d")
    engine.state["oldest_open_todo_date"] = ancient_date
    engine._oldest_open_todo_dirty = True
    engine._save_state()
    client.calls.clear()

    engine.sync_daily_app(days_back=30)
    todo_calls = [c for c in client.calls if c[2] == 2]
    assert len(todo_calls) == 2
    assert todo_calls[1][0] == ancient_date


def test_sync_all_updates_daily_todo_list(config, vault):
    config.daily_todo_list = True
    date_str = datetime.now().strftime("%Y-%m-%d")
    client = FakeClient(todos=[make_todo_item(1, date_str, "From full sync")])
    engine = SyncEngine(config, client=client, ocr=FakeOCR(), vault=vault)

    engine.sync_all()

    assert todo_list_path(vault).is_file()
    content = todo_list_path(vault).read_text(encoding="utf-8")
    assert "- [ ] From full sync" in content

