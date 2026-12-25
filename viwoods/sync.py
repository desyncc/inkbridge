import functools
import hashlib
import inspect
import json
import os
import re
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlparse

from .client import AuthError, ViwoodsClient
from .config import Config
from .jsonstore import read_json, update_json
from .paths import command, data_path, restrict_permissions
from .ocr import OCREngine, OCRError
from .runlock import sync_run_lock
from .vault import ObsidianVault, _to_date_str

STATE_FILE = data_path("sync_state.json")
LOCAL_CACHE_DIR = data_path("cache")
RUN_LOCK_FILE = data_path("sync_run.lock")
DAILY_TODO_LOOKBACK_DAYS = 365
UNREADABLE_TODO_TEXT = "*(Handwritten to-do — could not be read on last sync)*"
UNREADABLE_REMARK_TEXT = "*(Handwritten remark — could not be read on last sync)*"


def _is_truthy_flag(value: Any) -> bool:
    """Interprets API boolean/integer flags like isFinish and isDelete safely."""
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "no", "none", "null")
    return bool(value)


def _page_sort_key(page: Dict[str, Any]):
    """Orders pages by pageNo, keeping unnumbered pages last in API order."""
    try:
        return (0, int(page.get("pageNo")))
    except (TypeError, ValueError):
        return (1, 0)


def _todo_sort_key(item: Dict[str, Any]):
    """Orders to-dos by createdAt then id, accepting both int and UUID ids."""
    raw_id = item.get("id")
    id_key = (0, raw_id) if isinstance(raw_id, int) else (1, str(raw_id or ""))
    return (item.get("createdAt") or "", id_key)


def _normalize_daily_date(raw: Any) -> Optional[str]:
    """Normalizes Daily API dates (including unpadded, slashes, or timestamps) to YYYY-MM-DD."""
    if isinstance(raw, str):
        token = raw.strip().split("T", 1)[0].split(" ", 1)[0].replace("/", "-")
        try:
            return datetime.strptime(token, "%Y-%m-%d").strftime("%Y-%m-%d")
        except ValueError:
            pass
    return _to_date_str(raw)


def _safe_cache_id(raw_id: Any, fallback: Any) -> str:
    """Produces a filename-safe identifier for local Daily cache files."""
    text = str(raw_id if raw_id not in (None, "") else fallback)
    return re.sub(r"[^A-Za-z0-9._-]", "_", text)


def _daily_fingerprint(notes: List[Dict[str, Any]], todos: List[Dict[str, Any]]) -> str:
    """Canonical hash of a date's active Daily items so edits/deletions trigger re-sync."""
    rows = sorted(
        (
            int(it.get("type") or 0),
            str(it.get("id") or ""),
            int(it.get("pageOrder") or 0),
            int(it.get("isFinish") or 0),
            int(it.get("level") or 0),
            it.get("lastModifiedTime") or 0,
            str(it.get("updatedAt") or ""),
            str(it.get("content") or ""),
            str(it.get("url") or ""),
            str(it.get("remark") or ""),
            str(it.get("remarkUrl") or ""),
        )
        for it in notes + todos
    )
    return hashlib.sha256(
        json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


EMPTY_STATE = {
    "notes": {},
    "last_full_sync": None,
    "daily_todos": {},
    "oldest_open_todo_date": None,
}


def _one_sync_at_a_time(method):
    """
    Makes a sync entry point wait for any other sync (this process's or another's) to finish,
    then start from the state that sync saved. A dry run writes nothing, so it never waits.
    """
    signature = inspect.signature(method)

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        bound = signature.bind(self, *args, **kwargs)
        bound.apply_defaults()
        if bound.arguments.get("dry_run"):
            return method(self, *args, **kwargs)

        progress_cb = bound.arguments.get("progress_cb")

        def say_waiting():
            message = "Another sync is running; waiting for it to finish..."
            if progress_cb:
                progress_cb(message, 0.0)
            else:
                print(message)

        with sync_run_lock(RUN_LOCK_FILE, on_wait=say_waiting) as outermost:
            if outermost:
                # A long-lived engine (the daemon's) may be holding state from before the
                # sync it just waited for, and would redo that sync's work.
                self.state = self._load_state()
            return method(self, *args, **kwargs)

    return wrapper


def load_sync_state() -> dict:
    """Reads the on-disk sync state. Shared with the exporter and the server."""
    data = read_json(STATE_FILE, EMPTY_STATE)
    if not isinstance(data.get("notes"), dict):
        data["notes"] = {}
    if not isinstance(data.get("daily_todos"), dict):
        data["daily_todos"] = {}
    data.setdefault("last_full_sync", None)
    data.setdefault("oldest_open_todo_date", None)
    return data


class SyncEngine:
    def __init__(
        self,
        config: Config,
        client: Optional[ViwoodsClient] = None,
        ocr: Optional[OCREngine] = None,
        vault: Optional[ObsidianVault] = None
    ):
        self.config = config
        self.client = client or ViwoodsClient(config)
        self.ocr = ocr or OCREngine(config)
        self.vault = vault or ObsidianVault(config)
        self.state = self._load_state()
        # Notes updated by this run, merged into the file on each save.
        self._dirty_notes: set = set()
        # Filled by a dry run with what would have been synced.
        self.planned: List[Dict[str, Any]] = []
        # Notes left unrecorded because a page failed to download or OCR, so
        # the next sync retries them instead of skipping them as unmodified.
        self.incomplete: List[str] = []
        # Filled by a full sync: every notebook the device listed, how many
        # items each app listed, and the notebooks it removed from the vault.
        self._seen_notes: set = set()
        self._listed: Dict[Any, int] = {}
        self.removed: List[Dict[str, Any]] = []
        # Deletions a sync found but, being over max_deletions_per_sync, left for the user to confirm.
        self.held_back: List[Dict[str, Any]] = []
        # Notes dropped from the state by this run, erased from the file on save.
        self._removed_notes: set = set()
        # Cached handwritten Daily to-dos modified or pruned by this run.
        self._dirty_todos: set = set()
        self._removed_todos: set = set()
        self._oldest_open_todo_dirty: bool = False
        # True while sync_daily_app is being invoked as a sub-step of sync_all.
        self._in_sync_all: bool = False

        LOCAL_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        restrict_permissions(LOCAL_CACHE_DIR, 0o700)  # page scans of your handwriting

    def _load_state(self) -> dict:
        return load_sync_state()

    def _save_state(self):
        """
        Merges the notes this run touched into whatever is on disk now, so a
        concurrent CLI sync and dashboard sync do not erase each other's work.
        """
        dirty_notes = {
            uuid: self.state["notes"][uuid]
            for uuid in self._dirty_notes
            if uuid in self.state["notes"]
        }
        removed_notes = set(self._removed_notes)
        dirty_todos = {
            key: self.state["daily_todos"][key]
            for key in self._dirty_todos
            if key in self.state.get("daily_todos", {})
        }
        removed_todos = set(self._removed_todos)
        oldest_dirty = self._oldest_open_todo_dirty
        oldest_open_todo_date = self.state.get("oldest_open_todo_date")
        last_full_sync = self.state.get("last_full_sync")

        def mutate(disk_state: dict) -> None:
            notes = disk_state.setdefault("notes", {})
            if not isinstance(notes, dict):
                notes = disk_state["notes"] = {}
            notes.update(dirty_notes)
            for uuid in removed_notes:
                notes.pop(uuid, None)
            daily_todos = disk_state.setdefault("daily_todos", {})
            if not isinstance(daily_todos, dict):
                daily_todos = disk_state["daily_todos"] = {}
            daily_todos.update(dirty_todos)
            for key in removed_todos:
                daily_todos.pop(key, None)
            if oldest_dirty:
                disk_state["oldest_open_todo_date"] = oldest_open_todo_date
            # Never move last_full_sync backwards (ISO strings sort correctly).
            if last_full_sync and last_full_sync > (disk_state.get("last_full_sync") or ""):
                disk_state["last_full_sync"] = last_full_sync

        try:
            self.state = update_json(STATE_FILE, mutate, EMPTY_STATE)
            self._dirty_notes.clear()
            self._removed_notes.clear()
            self._dirty_todos.clear()
            self._removed_todos.clear()
            self._oldest_open_todo_dirty = False
        except Exception as e:
            print(f"Warning: Failed to save sync state: {e}")

    @staticmethod
    def _valid_date(y: str, mo: str, d: str) -> Optional[str]:
        try:
            return datetime(int(y), int(mo), int(d)).strftime("%Y-%m-%d")
        except ValueError:
            return None

    def is_date_str(self, text: str) -> Optional[str]:
        """
        Detects a notebook name that is a date: YYYY-MM-DD, or MM-DD-YYYY /
        DD-MM-YYYY. The last two are told apart when one number can't be a
        month (13-04-2026 is 13 April); when both could be, `day_first` in
        the config decides. Returns None for anything that isn't a real date.
        """
        text = text.strip()

        m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})$", text)
        if m:
            y, mo, d = m.groups()
            return self._valid_date(y, mo, d)

        m2 = re.match(r"^(\d{1,2})-(\d{1,2})-(\d{4})$", text)
        if m2:
            a, b, y = m2.groups()
            if int(a) > 12:
                day_first = True
            elif int(b) > 12:
                day_first = False
            else:
                day_first = getattr(self.config, "day_first", False)
            mo, d = (b, a) if day_first else (a, b)
            return self._valid_date(y, mo, d)

        return None

    def sync_notebook(
        self,
        item: Dict[str, Any],
        rel_folder_path: str,
        app_type: int = 1,
        force: bool = False,
        progress_cb: Optional[Callable[[str, float], None]] = None,
        dry_run: bool = False
    ) -> bool:
        """Syncs a single notebook: downloads pages, transcribes handwriting, and updates vault."""
        uuid = item.get("uuid") or item.get("resourceId")
        note_name = item.get("name") or "Untitled"
        last_modified = item.get("lastModifiedTime") or item.get("updatedAt") or 0

        note_state = self.state["notes"].get(uuid, {})
        cached_mod = note_state.get("last_modified", 0)

        # Moving or renaming a notebook on the device may not touch its
        # last-modified time, so also compare where its file sits in the vault
        # with where it belongs now.
        existing = self.vault.find_mirror_files(uuid)
        target = self.vault.mirror_target(rel_folder_path, note_name, uuid)
        relocated = bool(existing) and target not in existing

        # The right file is in place but older copies remain from before the
        # notebook moved or was renamed (earlier versions never removed them).
        if existing and not relocated and len(existing) > 1:
            if dry_run:
                self.planned.append({
                    "uuid": uuid, "name": note_name, "folder": rel_folder_path,
                    "app_type": app_type, "reason": "stale copy",
                })
            else:
                for stale in self.vault.remove_mirror_files(uuid, keep=target):
                    print(f"Removed the outdated file for '{note_name}': {stale.name}")

        # Skip if unmodified and not forced. Page count is deliberately not
        # part of this test: a genuinely empty note would otherwise be
        # re-fetched and re-processed on every single sync.
        if (not force and not relocated and cached_mod and last_modified
                and last_modified <= cached_mod):
            if progress_cb:
                progress_cb(f"Skipping unmodified note: {note_name}", 1.0)
            return False

        if dry_run:
            # Report what would change without fetching, downloading or writing.
            self.planned.append({
                "uuid": uuid,
                "name": note_name,
                "folder": rel_folder_path,
                "app_type": app_type,
                "reason": "moved" if relocated else ("new" if not cached_mod else "modified"),
            })
            if progress_cb:
                progress_cb(f"Would sync: {note_name}", 1.0)
            return True

        if progress_cb:
            progress_cb(f"Fetching note: {note_name}...", 0.1)

        try:
            detail = self.client.get_paper_detail(uuid, app_type=app_type)
        except Exception as e:
            print(f"Error fetching note '{note_name}' ({uuid}): {e}")
            return False

        # The API returns pages in its own order, so cap by page number, not
        # by whatever came back first.
        image_pages = sorted(detail.get("imagePages", []), key=_page_sort_key)
        total_pages = len(image_pages)
        max_allowed = getattr(self.config, "max_pages_per_notebook", 50)
        if max_allowed > 0 and total_pages > max_allowed:
            image_pages = image_pages[:max_allowed]
            print(
                f"Note '{note_name}': {max_allowed} of {total_pages} pages synced "
                f"(max_pages_per_notebook={max_allowed})."
            )

        pages_data = []
        failed_pages = []

        for p_idx, page in enumerate(image_pages, start=1):
            page_no = page.get("pageNo", p_idx)
            img_url = page.get("imageUrl") or page.get("pageImageUrl")
            direct_content = page.get("content", "").strip()

            if progress_cb:
                pct = 0.2 + (0.7 * (p_idx / max(1, len(image_pages))))
                progress_cb(f"Processing '{note_name}' (page {page_no}/{len(image_pages)} of {total_pages})...", pct)

            local_img_path = ""
            transcript = direct_content

            if img_url:
                local_cache_img = LOCAL_CACHE_DIR / f"{uuid}_p{page_no}.png"
                page_ok = True
                # Only reached for a new, modified or forced notebook, and any
                # of its pages may have been edited, so always fetch a fresh
                # copy: a cached one would keep the old ink and transcript. An
                # unchanged page downloads identical bytes and hits the OCR
                # cache, so it is not transcribed again.
                try:
                    self.client.download_file(img_url, str(local_cache_img))
                except Exception as e:
                    print(f"Error downloading page {page_no} for {note_name}: {e}")
                    # A copy from an earlier sync, if any, is still used below,
                    # but it may be stale, so the note is retried next sync.
                    page_ok = False

                if local_cache_img.exists():
                    dest_name = self.vault.attachment_filename(note_name, uuid, page_no)
                    local_img_path = self.vault.save_attachment(str(local_cache_img), dest_name)
                    if not transcript:
                        try:
                            transcript = self.ocr.transcribe(
                                str(local_cache_img),
                                context_prompt=f"Notebook: {note_name}",
                                force=force
                            )
                        except OCRError:
                            # Already reported by the OCR engine.
                            page_ok = False

                if not page_ok:
                    failed_pages.append(page_no)

            pages_data.append({
                "pageNo": page_no,
                "local_image_path": local_img_path,
                "transcript": transcript,
                "raw_page": page
            })

        recordings = detail.get("recordings") or []
        if recordings and getattr(self.config, "download_recordings", True):
            self._download_recordings(recordings, uuid, note_name, force=force)

        # The detail payload carries no creation time; the folder listing does.
        metadata = dict(detail)
        metadata["created_time"] = next(
            (item.get(k) for k in ("createTime", "createdAt", "create_time", "creationTime")
             if item.get(k)),
            None
        )
        metadata["total_pages_available"] = total_pages
        metadata["page_cap"] = max_allowed

        if getattr(self.config, "infer_tags", False):
            combined_text = "\n\n".join(
                p["transcript"] for p in pages_data if p.get("transcript")
            )
            if combined_text.strip():
                if progress_cb:
                    progress_cb(f"Inferring tags for '{note_name}'...", 0.92)
                metadata["inferred_tags"] = self.ocr.infer_tags(combined_text, force=force)

        if getattr(self.config, "infer_tasks", False):
            combined_text = "\n\n".join(
                p["transcript"] for p in pages_data if p.get("transcript")
            )
            if combined_text.strip():
                if progress_cb:
                    progress_cb(f"Inferring tasks for '{note_name}'...", 0.93)
                metadata["inferred_tasks"] = self.ocr.infer_tasks(combined_text, force=force)

        # 1. Mirror into Obsidian Viwoods/ directory
        written_mirror = self.vault.mirror_notebook(
            rel_folder_path=rel_folder_path,
            notebook_name=note_name,
            uuid=uuid,
            pages_data=pages_data,
            metadata=metadata
        )

        # The notebook was moved or renamed on the device: its old file, and
        # any image left over from an old title or a deleted page, are stale.
        for stale in self.vault.remove_mirror_files(uuid, keep=written_mirror):
            print(f"Removed the outdated file for '{note_name}': {stale.name}")
        if not failed_pages:
            current = [
                os.path.basename(p["local_image_path"]) for p in pages_data if p.get("local_image_path")
            ] + [
                os.path.basename(r["local_audio_path"])
                for r in metadata.get("recordings") or []
                if isinstance(r, dict) and r.get("local_audio_path")
            ]
            recordings_complete = getattr(self.config, "download_recordings", True) and all(
                r.get("local_audio_path")
                for r in metadata.get("recordings") or []
                if isinstance(r, dict) and self._recording_url(r)
            )
            self.vault.remove_attachments(
                uuid, keep=current, kinds=("p", "rec") if recordings_complete else ("p",)
            )

        # 2. Check if this is a Journal entry that should inject into 10 - Journals
        date_str = self.is_date_str(note_name)
        is_in_journal_folder = "journal" in rel_folder_path.lower()
        previous_date = note_state.get("journal_date")
        journal_date = None
        if date_str or is_in_journal_folder:
            # A date in the name wins, so renaming a notebook moves it. An
            # undated journal keeps the day it was first synced to, falling
            # back to its creation date: last-modified time would move the
            # entry to whichever day it was last edited.
            journal_date = (
                date_str
                or previous_date
                or _to_date_str(metadata.get("created_time"))
                or _to_date_str(item.get("lastModifiedTime") or detail.get("lastModifiedTime"))
            )

        written = None
        if journal_date:
            if progress_cb:
                progress_cb(f"Injecting into daily journal for {journal_date}...", 0.95)
            written = self.vault.sync_daily_journal(
                journal_date, pages_data, raw_meta=detail, note_uuid=uuid,
                inferred_tasks=metadata.get("inferred_tasks")
            )

        # The block moved (renamed notebook, moved out of the journal folder)
        # or was synced before journal_date was tracked, when edits scattered
        # copies across days: remove it from every other daily note.
        if journal_date != previous_date and (journal_date or previous_date):
            for stale in self.vault.remove_journal_block_elsewhere(uuid, keep=written):
                print(f"Removed an outdated copy of '{note_name}' from {stale.name}")

        # Flush per notebook: bounded loss on a crash, no O(pages^2) rewrites.
        self.ocr.flush_cache()

        if failed_pages:
            # The note is written with whatever did work, but not recorded as
            # synced: otherwise every later sync would skip it as unmodified
            # and the missing pages would stay missing until --force.
            self.incomplete.append(note_name)
            print(
                f"Note '{note_name}': page(s) {', '.join(map(str, failed_pages))} "
                f"could not be downloaded or transcribed; it will be retried on the next sync."
            )
            if progress_cb:
                progress_cb(f"Incomplete, will retry: {note_name}", 1.0)
            return False

        # Update state
        self.state["notes"][uuid] = {
            "name": note_name,
            "app_type": app_type,
            "folder": rel_folder_path,
            "last_modified": last_modified,
            "pages_count": len(pages_data),
            "total_pages": total_pages,
            "synced_at": datetime.now().isoformat()
        }
        if journal_date:
            self.state["notes"][uuid]["journal_date"] = journal_date
        self._dirty_notes.add(uuid)
        self._save_state()

        if progress_cb:
            progress_cb(f"Finished: {note_name}", 1.0)
        return True

    @staticmethod
    def _recording_url(recording: Dict[str, Any]) -> Optional[str]:
        """Digs the audio URL out of a recording entry, whatever shape it has."""
        for key in ("fileURL", "fileUrl", "url", "recordingUrl", "audioUrl"):
            value = recording.get(key)
            if isinstance(value, str) and value.startswith("http"):
                return value

        for key in (
            "cloudRecordingFileInfo", "recordingFileInfo",
            "serviceRecordingFileInfo", "cloudAudioFileInfo", "audioFileInfo"
        ):
            info = recording.get(key)
            if isinstance(info, dict):
                value = info.get("fileURL") or info.get("fileUrl") or info.get("url")
                if isinstance(value, str) and value.startswith("http"):
                    return value
        return None

    def _download_recordings(
        self,
        recordings: List[Dict[str, Any]],
        uuid: str,
        note_name: str,
        force: bool = False
    ) -> None:
        """
        Saves each recording into the vault attachments folder and records its
        path as local_audio_path, which mirror_notebook() links.
        """
        for idx, rec in enumerate(recordings, start=1):
            if not isinstance(rec, dict):
                continue

            url = self._recording_url(rec)
            if not url:
                continue

            ext = os.path.splitext(urlparse(url).path)[1]
            if len(ext) > 5 or not ext:
                ext = ".m4a"

            cache_file = LOCAL_CACHE_DIR / f"{uuid}_rec{idx}{ext}"
            if not cache_file.exists() or force:
                try:
                    self.client.download_file(url, str(cache_file))
                except Exception as e:
                    print(f"Error downloading recording {idx} for {note_name}: {e}")
                    continue

            if cache_file.exists():
                dest_name = self.vault.attachment_filename(
                    note_name, uuid, idx, ext=ext, kind="rec"
                )
                rec["local_audio_path"] = self.vault.save_attachment(str(cache_file), dest_name)

    def sync_folder(
        self,
        app_type: int,
        folder_name: str,
        resource_id: str = "",
        sub_tab: int = -1,
        rel_path: str = "",
        force: bool = False,
        visited: Optional[set] = None,
        progress_cb: Optional[Callable[[str, float], None]] = None,
        dry_run: bool = False
    ) -> int:
        """Recursively traverses a folder and mirrors all subfolders and notebooks."""
        if visited is None:
            visited = set()

        folder_key = (app_type, sub_tab, resource_id, folder_name)
        if folder_key in visited:
            return 0
        visited.add(folder_key)

        current_rel = f"{rel_path}/{folder_name}".strip("/") if rel_path else folder_name
        if progress_cb:
            progress_cb(f"Scanning folder: {current_rel}...", 0.05)

        items = self.client.get_folder_items(app_type=app_type, resource_id=resource_id, sub_tab=sub_tab)
        self._listed[app_type] = self._listed.get(app_type, 0) + len(items)
        synced_count = 0

        for it in items:
            rtype = it.get("resourceType")
            name = it.get("name") or "Untitled"
            item_uuid = it.get("uuid") or it.get("resourceId") or ""
            item_subtab = it.get("subTab", -1) if it.get("subTab") is not None else -1

            # Skip template directories and background images (they are not user notes)
            if item_uuid.startswith("NOTE_TEMPLATE_") or item_uuid.startswith("TEMPLATE_IMAGE_") or name.lower().endswith(".png"):
                continue

            # The listing asks for deleted items too (isDelete -1); one that
            # comes back flagged is gone, and so is everything beneath it.
            if it.get("isDelete") == 1:
                continue

            # Check if directory / folder (type 0 or 5)
            if rtype in (0, 5):
                # If Knowledge Base subTab or subfolder
                next_subtab = item_subtab if (app_type == 4 and item_subtab != -1) else -1
                # If resourceId is empty and no subtab change, avoid looping
                if not item_uuid and next_subtab == sub_tab:
                    continue

                sub_count = self.sync_folder(
                    app_type=app_type,
                    folder_name=name,
                    resource_id=item_uuid,
                    sub_tab=next_subtab,
                    rel_path=current_rel,
                    force=force,
                    visited=visited,
                    progress_cb=progress_cb,
                    dry_run=dry_run
                )
                synced_count += sub_count
            else:
                # Regular notebook / note
                if item_uuid:
                    self._seen_notes.add(item_uuid)
                success = self.sync_notebook(
                    item=it,
                    rel_folder_path=current_rel,
                    app_type=app_type,
                    force=force,
                    progress_cb=progress_cb,
                    dry_run=dry_run
                )
                if success:
                    synced_count += 1

        return synced_count

    @_one_sync_at_a_time
    def sync_all(
        self,
        force: bool = False,
        progress_cb: Optional[Callable[[str, float], None]] = None,
        app_types: Optional[Iterable[int]] = None,
        dry_run: bool = False,
        confirm_deletions: bool = False
    ) -> Dict[str, Any]:
        """
        Performs a full sync across the root apps (Paper, Meeting, Learning,
        Knowledge Base, Memo), or only `app_types` when given.
        `confirm_deletions` applies deletions even when there are more than
        max_deletions_per_sync of them.
        """
        if not dry_run:
            self.vault.require_exists()

        if progress_cb:
            progress_cb("Connecting to Viwoods Cloud...", 0.01)

        self.planned = []
        self.incomplete = []
        self.removed = []
        self.held_back = []
        self._seen_notes = set()
        self._listed = {}
        self.vault.begin_run()
        wanted = set(app_types) if app_types is not None else None
        # Apps whose device listing can be trusted to say what no longer exists.
        checked_apps = set()

        # Refresh device info
        self.client.get_devices()
        root_folders = self.client.get_root_folders()

        total_synced = 0
        details = {}

        for rf in root_folders:
            name = rf.get("name", "Unknown")
            app_type = rf.get("appType", 1)
            count = rf.get("count", 0)

            if wanted is not None and app_type not in wanted:
                continue

            # Skip apps with 0 items
            if count == 0:
                checked_apps.add(app_type)
                continue

            if progress_cb:
                progress_cb(f"Syncing {name} ({count} items)...", 0.05)

            synced = self.sync_folder(
                app_type=app_type,
                folder_name=name,
                resource_id="",
                rel_path="",
                force=force,
                progress_cb=progress_cb,
                dry_run=dry_run
            )
            total_synced += synced
            details[name] = synced
            # An app the root says holds items but whose listing came back
            # empty is more likely a bad response than an emptied app: leave
            # its notebooks in the vault rather than delete them all.
            if self._listed.get(app_type, 0) > 0:
                checked_apps.add(app_type)

        # The Daily app is a separate resource type with no folder tree, so
        # it is never reached by the root-folder walk above. Only pull it
        # for a true full sync, not one scoped to specific app_types.
        if wanted is None:
            if progress_cb:
                progress_cb("Syncing Daily app...", 0.9)
            self._in_sync_all = True
            try:
                daily_synced = self.sync_daily_app(force=force, progress_cb=progress_cb, dry_run=dry_run)
            finally:
                self._in_sync_all = False
            total_synced += daily_synced
            details["Daily"] = daily_synced

        if getattr(self.config, "remove_deleted_notebooks", True):
            self.removed = self._remove_deleted(checked_apps, progress_cb, dry_run, confirm_deletions)

        if not dry_run:
            self.state["last_full_sync"] = datetime.now().isoformat()
            self._save_state()
            self.ocr.flush_cache()

        if progress_cb:
            verb = "would be updated" if dry_run else "updated"
            summary = f"Sync completed! {total_synced} notes {verb}."
            if self.removed:
                verb = "would be removed" if dry_run else "removed"
                summary += f" {len(self.removed)} deleted on the device, {verb} from the vault."
            if self.held_back:
                summary += (
                    f" {len(self.held_back)} deleted on the device NOT removed from the vault: "
                    f"that is more than max_deletions_per_sync allows at once. If they really "
                    f"are gone, run `{command('sync --confirm-deletions')}` (or confirm in the dashboard)."
                )
            if self.incomplete:
                summary += f" {len(self.incomplete)} incomplete, will retry next sync."
            if self.vault.skipped_dates:
                summary += (f" {len(self.vault.skipped_dates)} date(s) had no daily note "
                            f"to fill in (create_missing_daily_notes is off).")
            progress_cb(summary, 1.0)

        return {
            "total_synced": total_synced,
            "details": details,
            "timestamp": self.state["last_full_sync"],
            "dry_run": dry_run,
            "planned": list(self.planned),
            "incomplete": list(self.incomplete),
            "removed": list(self.removed),
            "held_back": list(self.held_back),
            "skipped_dates": sorted(self.vault.skipped_dates)
        }

    def _remove_deleted(
        self,
        checked_apps: set,
        progress_cb: Optional[Callable[[str, float], None]] = None,
        dry_run: bool = False,
        confirm_deletions: bool = False
    ) -> List[Dict[str, Any]]:
        """
        Removes from the vault every synced notebook of `checked_apps` that
        the device no longer lists: its mirror file (and any folder that
        empties), page images, recordings, copies in daily notes and cache.
        A dry run only reports them in `planned`. When there are more than
        max_deletions_per_sync (or more than half of a small library) nothing
        is removed unless `confirm_deletions`; they are left in `held_back`.
        """
        tracked = [
            e for u, e in self.state["notes"].items() if e.get("app_type") in checked_apps
        ]
        gone = [
            (uuid, entry) for uuid, entry in self.state["notes"].items()
            if uuid not in self._seen_notes and entry.get("app_type") in checked_apps
        ]
        limit = getattr(self.config, "max_deletions_per_sync", 10)
        too_many = limit > 0 and (
            len(gone) > limit or (len(gone) >= 3 and len(gone) * 2 > len(tracked))
        )
        hold = too_many and not confirm_deletions

        removed = []
        for uuid, entry in gone:
            name = entry.get("name") or uuid
            folder = entry.get("folder", "")
            item = {"uuid": uuid, "name": name, "folder": folder}

            if hold:
                self.held_back.append(item)
                if dry_run:
                    self.planned.append({**item, "app_type": entry.get("app_type"), "reason": "held back"})
                continue

            removed.append(item)

            if dry_run:
                self.planned.append({**item, "app_type": entry.get("app_type"), "reason": "deleted"})
                continue

            if progress_cb:
                progress_cb(f"Removing deleted note: {name}", 0.97)
            self.vault.remove_mirror_files(uuid)
            self.vault.remove_attachments(uuid)
            self.vault.remove_journal_block_elsewhere(uuid)
            for cached in LOCAL_CACHE_DIR.glob(f"{uuid}_*"):
                try:
                    cached.unlink()
                except OSError:
                    pass
            del self.state["notes"][uuid]
            self._dirty_notes.discard(uuid)
            self._removed_notes.add(uuid)
        return removed

    def find_resource_location(
        self,
        app_type: int,
        resource_id: str,
        max_depth: int = 3
    ) -> Optional[Dict[str, str]]:
        """
        Breadth-first search for a folder by id, returning its name and the
        mirror path of its parent, so a partial sync lands where a full sync
        would put it.
        """
        root_name = next(
            (rf.get("name", f"App{app_type}") for rf in self.client.get_root_folders()
             if rf.get("appType") == app_type),
            f"App{app_type}"
        )

        queue = [("", root_name, 0)]  # (folder id, mirror path so far, depth)
        while queue:
            folder_id, rel_path, depth = queue.pop(0)
            if depth > max_depth:
                continue
            try:
                items = self.client.get_folder_items(app_type=app_type, resource_id=folder_id)
            except Exception:
                continue

            for it in items:
                item_id = it.get("uuid") or it.get("resourceId") or ""
                if item_id == resource_id:
                    return {"name": it.get("name") or resource_id, "rel_path": rel_path}
                if it.get("resourceType") in (0, 5) and item_id:
                    queue.append((item_id, f"{rel_path}/{it.get('name') or item_id}", depth + 1))

        return None

    @_one_sync_at_a_time
    def sync_resource(
        self,
        app_type: int,
        resource_id: str,
        force: bool = False,
        progress_cb: Optional[Callable[[str, float], None]] = None
    ) -> int:
        """Syncs a single folder subtree instead of everything."""
        self.vault.require_exists()
        self.incomplete = []
        self.vault.begin_run()
        location = self.find_resource_location(app_type, resource_id)
        if location:
            folder_name, rel_path = location["name"], location["rel_path"]
        else:
            folder_name, rel_path = resource_id, next(
                (rf.get("name", f"App{app_type}") for rf in self.client.get_root_folders()
                 if rf.get("appType") == app_type),
                f"App{app_type}"
            )

        return self.sync_folder(
            app_type=app_type,
            folder_name=folder_name,
            resource_id=resource_id,
            rel_path=rel_path,
            force=force,
            progress_cb=progress_cb
        )

    def find_journal_folder(self) -> Optional[Dict[str, Any]]:
        """Locates the 'Journals' folder in the Paper root, if the user has one."""
        paper_items = self.client.get_folder_items(app_type=1, resource_id="")
        for it in paper_items:
            if it.get("resourceType") in (0, 5) and "journal" in (it.get("name") or "").lower():
                return it
        return None

    def list_journal_items(self) -> List[Dict[str, Any]]:
        """Returns the entries inside the Journals folder (empty if there is none)."""
        journal_folder = self.find_journal_folder()
        if not journal_folder:
            return []
        j_uuid = journal_folder.get("uuid") or journal_folder.get("resourceId")
        return self.client.get_folder_items(app_type=1, resource_id=j_uuid)

    @_one_sync_at_a_time
    def sync_recent_journals(
        self,
        days_back: int = 14,
        force: bool = False,
        progress_cb: Optional[Callable[[str, float], None]] = None,
        dry_run: bool = False
    ) -> int:
        """Syncs recent journal entries from the 'Journals' folder."""
        if not dry_run:
            self.vault.require_exists()

        if progress_cb:
            progress_cb(f"Scanning for journal entries (last {days_back} days)...", 0.05)

        self.planned = []
        self.incomplete = []
        self.vault.begin_run()
        items = self.list_journal_items()
        if not items:
            return 0

        cutoff = None
        if days_back > 0:
            cutoff = datetime.now() - timedelta(days=days_back)

        synced = 0
        for it in items:
            name = it.get("name") or ""
            date_str = self.is_date_str(name)

            if cutoff and date_str:
                try:
                    d = datetime.strptime(date_str, "%Y-%m-%d")
                    if d < cutoff:
                        continue
                except Exception:
                    pass

            success = self.sync_notebook(
                item=it,
                rel_folder_path="Paper/Journals",
                app_type=1,
                force=force,
                progress_cb=progress_cb,
                dry_run=dry_run
            )
            if success:
                synced += 1

        return synced

    @staticmethod
    def _render_daily_todos(todos: List[Dict[str, Any]]) -> str:
        """
        Renders the Daily app's to-do items (type=2) as a flat checklist.
        `level` is the app's priority field (0 important, 1 urgent, 2 normal,
        100 none), not sub-item indentation. Optional remarks are indented
        under their to-do line.
        """
        lines = []
        for t in sorted(todos, key=_todo_sort_key):
            content = (t.get("content") or "").strip()
            if not content:
                continue
            checked = "x" if t.get("isFinish") else " "
            lines.append(f"- [{checked}] {content}")
            remark = (t.get("remark") or "").strip()
            if remark:
                for remark_line in remark.splitlines():
                    cleaned = remark_line.strip()
                    if cleaned:
                        lines.append(f"  {cleaned}")
        return "\n".join(lines)

    def _ocr_identity(self) -> str:
        """Identifies the active OCR engine and model for handwritten to-do caching."""
        cfg = getattr(self.ocr, "config", None) or self.config
        engine = (getattr(cfg, "ocr_engine", "") or "").lower()
        active_model = getattr(self.ocr, "_active_model", None)
        if callable(active_model):
            model = active_model(engine)
        else:
            model = {
                "ollama": getattr(cfg, "ollama_model", ""),
                "lmstudio": getattr(cfg, "lmstudio_model", ""),
                "gemini": getattr(cfg, "gemini_model", ""),
            }.get(engine, "native") or "default"
        return f"{engine}:{model}"

    def _resolve_daily_todo_items(
        self,
        todos: List[Dict[str, Any]],
        date_str: str,
        force: bool = False,
        include_unreadable: bool = False,
        resolved_this_run: Optional[set] = None,
    ) -> Tuple[List[Dict[str, Any]], bool]:
        """
        Resolves Daily app to-dos (type=2), reusing cached transcripts for
        unchanged handwritten items (`url` / `remarkUrl`) so syncs don't
        re-download or re-transcribe them every time. When `include_unreadable`
        is True, failed handwritten items or remarks are kept with a clear
        placeholder instead of dropped.
        """
        had_failure = False
        resolved: List[Dict[str, Any]] = []
        todo_cache = self.state.setdefault("daily_todos", {})
        ocr_id = self._ocr_identity()

        for idx, t in enumerate(sorted(todos, key=_todo_sort_key), start=1):
            content = (t.get("content") or "").strip()
            img_url = (t.get("url") or "").strip()
            raw_id = t.get("id")
            todo_key = str(raw_id) if raw_id not in (None, "") else None
            safe_id = _safe_cache_id(raw_id, idx)
            last_mod = t.get("lastModifiedTime") or 0
            updated_at = str(t.get("updatedAt") or "")
            url_fp = [img_url, last_mod, updated_at]
            remark_url = (t.get("remarkUrl") or "").strip()
            remark_fp = [remark_url, last_mod, updated_at]
            cached_todo = todo_cache.get(todo_key, {}) if todo_key else {}
            if not isinstance(cached_todo, dict):
                cached_todo = {}

            already_resolved = bool(
                todo_key and resolved_this_run is not None and todo_key in resolved_this_run
            )
            effective_force = force and not already_resolved
            new_cache_entry: Optional[Dict[str, Any]] = None
            item_failed = False

            if not content and img_url:
                local_cache_img = LOCAL_CACHE_DIR / f"daily_todo_{safe_id}.png"
                if (
                    not effective_force
                    and cached_todo.get("url_fp") == url_fp
                    and cached_todo.get("ocr_id") == ocr_id
                    and cached_todo.get("content")
                ):
                    content = cached_todo["content"]
                else:
                    need_download = (
                        effective_force
                        or cached_todo.get("url_fp") != url_fp
                        or not local_cache_img.exists()
                    )
                    dl_ok = True
                    if need_download:
                        try:
                            self.client.download_file(img_url, str(local_cache_img))
                        except Exception as e:
                            print(f"Error downloading Daily app to-do for {date_str}: {e}")
                            dl_ok = False

                    if dl_ok and local_cache_img.exists():
                        try:
                            raw = self.ocr.transcribe(
                                str(local_cache_img),
                                context_prompt=(
                                    f"Single handwritten to-do item from Viwoods Daily app for {date_str}. "
                                    "Return only the plain task text on one line without bullets or checkboxes."
                                ),
                                force=effective_force,
                            )
                        except OCRError:
                            item_failed = True
                        else:
                            cleaned = re.sub(r"<think>.*?</think>", "", raw or "", flags=re.DOTALL)
                            cleaned = " ".join(line.strip() for line in cleaned.splitlines() if line.strip())
                            content = re.sub(
                                r"^(?:[-*•]\s*)?(?:\[[ xX]?\]\s*|[☐☑✓✔]\s*)?",
                                "",
                                cleaned,
                            ).strip()
                            if todo_key and content:
                                new_cache_entry = dict(cached_todo)
                                new_cache_entry["url_fp"] = url_fp
                                new_cache_entry["ocr_id"] = ocr_id
                                new_cache_entry["content"] = content
                    else:
                        item_failed = True

                    if item_failed:
                        had_failure = True
                        if include_unreadable:
                            content = UNREADABLE_TODO_TEXT
                        else:
                            continue

            if not content:
                continue

            remark = (t.get("remark") or "").strip()
            remark_failed = False
            if not remark and remark_url:
                local_remark_img = LOCAL_CACHE_DIR / f"daily_todo_remark_{safe_id}.png"
                if (
                    not effective_force
                    and cached_todo.get("remark_fp") == remark_fp
                    and cached_todo.get("ocr_id") == ocr_id
                    and cached_todo.get("remark")
                ):
                    remark = cached_todo["remark"]
                else:
                    need_download = (
                        effective_force
                        or cached_todo.get("remark_fp") != remark_fp
                        or not local_remark_img.exists()
                    )
                    dl_ok = True
                    if need_download:
                        try:
                            self.client.download_file(remark_url, str(local_remark_img))
                        except Exception as e:
                            print(f"Error downloading Daily app to-do remark for {date_str}: {e}")
                            dl_ok = False

                    if dl_ok and local_remark_img.exists():
                        try:
                            raw_remark = self.ocr.transcribe(
                                str(local_remark_img),
                                context_prompt=(
                                    f"Handwritten note/remark for a to-do item from Viwoods Daily app for {date_str}. "
                                    "Return only the plain note text."
                                ),
                                force=effective_force,
                            )
                        except OCRError:
                            remark_failed = True
                        else:
                            remark = re.sub(r"<think>.*?</think>", "", raw_remark or "", flags=re.DOTALL).strip()
                            if todo_key and remark:
                                base_entry = new_cache_entry if new_cache_entry is not None else dict(cached_todo)
                                base_entry["remark_fp"] = remark_fp
                                base_entry["ocr_id"] = ocr_id
                                base_entry["remark"] = remark
                                new_cache_entry = base_entry
                    else:
                        remark_failed = True

                    if remark_failed:
                        had_failure = True
                        if include_unreadable:
                            remark = UNREADABLE_REMARK_TEXT

            if new_cache_entry is not None and todo_key:
                todo_cache[todo_key] = new_cache_entry
                self._dirty_todos.add(todo_key)
            if todo_key and resolved_this_run is not None and not item_failed and not remark_failed:
                resolved_this_run.add(todo_key)

            resolved.append({**t, "content": content, "remark": remark})

        return resolved, had_failure

    def _resolve_daily_todos(
        self,
        todos: List[Dict[str, Any]],
        date_str: str,
        force: bool = False,
        resolved_this_run: Optional[set] = None,
    ) -> Tuple[str, bool]:
        """Resolves and renders Daily app to-dos (type=2) for one daily note."""
        resolved, had_failure = self._resolve_daily_todo_items(
            todos,
            date_str,
            force=force,
            include_unreadable=False,
            resolved_this_run=resolved_this_run,
        )
        return self._render_daily_todos(resolved), had_failure

    @_one_sync_at_a_time
    def sync_daily_app(
        self,
        days_back: Optional[int] = None,
        force: bool = False,
        progress_cb: Optional[Callable[[str, float], None]] = None,
        dry_run: bool = False
    ) -> int:
        """
        Pulls entries from the Viwoods 'Daily' app: a separate resource type
        (api/v1/resourceDailySync) from the folder-based Paper/Meeting/...
        tree, so it is never reached by sync_folder(). Each date's page scan
        (type=1) and to-dos (type=2) are injected into the matching daily
        note under a fixed 'daily-app' sub-block, alongside whatever notebook
        blocks are already there.
        """
        if not dry_run:
            self.vault.require_exists()

        if not self._in_sync_all:
            self.planned = []
            self.incomplete = []
            self.removed = []
            self.vault.begin_run()

        if days_back is None:
            days_back = getattr(self.config, "daily_app_days_back", 30)

        now = datetime.now()
        start = now - timedelta(days=max(0, days_back))
        end = now + timedelta(days=1)
        start_str, end_str = start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d")

        if progress_cb:
            progress_cb(f"Scanning Daily app entries ({start_str} to {end_str})...", 0.05)

        notes_ok = True
        todos_ok = True
        try:
            note_items = self.client.get_daily_list(start_str, end_str, app_type=1)
        except AuthError:
            raise
        except Exception as e:
            print(f"Error fetching Daily app pages: {e}")
            self.incomplete.append(f"Daily app pages (fetch failed: {e})")
            notes_ok = False
            note_items = []

        try:
            todo_items = self.client.get_daily_list(start_str, end_str, app_type=2)
        except AuthError:
            raise
        except Exception as e:
            print(f"Error fetching Daily app to-dos: {e}")
            self.incomplete.append(f"Daily app to-dos (fetch failed: {e})")
            todos_ok = False
            todo_items = []

        by_date: Dict[str, Dict[str, list]] = {}
        for it in note_items:
            if it.get("isDelete"):
                continue
            date_str = _normalize_daily_date(it.get("date"))
            if not date_str:
                continue
            by_date.setdefault(date_str, {"notes": [], "todos": []})["notes"].append(it)
        for it in todo_items:
            if it.get("isDelete"):
                continue
            date_str = _normalize_daily_date(it.get("date"))
            if not date_str:
                continue
            by_date.setdefault(date_str, {"notes": [], "todos": []})["todos"].append(it)

        create_missing = getattr(self.config, "create_missing_daily_notes", False)
        resolved_this_run: set = set()
        synced = 0

        for date_str, entries in sorted(by_date.items()):
            cache_key = f"daily:{date_str}"
            cached_entry = self.state["notes"].get(cache_key, {})
            cached_mod = cached_entry.get("last_modified", 0)
            cached_fp = cached_entry.get("fingerprint")
            latest_mod = max(
                (it.get("lastModifiedTime") or 0 for it in entries["notes"] + entries["todos"]),
                default=0
            )
            current_fp = _daily_fingerprint(entries["notes"], entries["todos"])

            if not force:
                if cached_fp is not None:
                    if cached_fp == current_fp:
                        continue
                elif cached_mod and latest_mod and latest_mod <= cached_mod:
                    continue

            if not create_missing and self.vault.find_daily_note(date_str) is None:
                self.vault.skipped_dates.add(date_str)
                continue

            if dry_run:
                self.planned.append({
                    "uuid": cache_key,
                    "name": f"Daily app: {date_str}",
                    "folder": "Daily",
                    "app_type": "daily",
                    "reason": "new" if not cached_entry else "modified",
                })
                if progress_cb:
                    progress_cb(f"Would sync Daily app entry: {date_str}", 0.5)
                continue

            if progress_cb:
                progress_cb(f"Syncing Daily app entry for {date_str}...", 0.5)

            pages_data = []
            page_failed = False
            todo_block, todo_failed = self._resolve_daily_todos(
                entries["todos"], date_str, force=force, resolved_this_run=resolved_this_run
            )
            if todo_failed:
                page_failed = True
            if todo_block:
                pages_data.append({"pageNo": "todo", "local_image_path": "", "transcript": todo_block})

            sorted_notes = sorted(
                entries["notes"],
                key=lambda x: (int(x.get("pageOrder") or 0), str(x.get("id") or "")),
            )
            for page_no, it in enumerate(sorted_notes, start=1):
                img_url = it.get("url")
                transcript = (it.get("content") or "").strip()
                local_img_path = ""
                safe_id = _safe_cache_id(it.get("id"), page_no)

                if img_url:
                    local_cache_img = LOCAL_CACHE_DIR / f"daily_{safe_id}.png"
                    # This date changed since the last sync, so fetch fresh
                    # copies (see sync_notebook).
                    try:
                        self.client.download_file(img_url, str(local_cache_img))
                    except Exception as e:
                        print(f"Error downloading Daily app page for {date_str}: {e}")
                        page_failed = True

                    if local_cache_img.exists():
                        dest_name = self.vault.attachment_filename(
                            f"Daily {date_str}", safe_id, page_no
                        )
                        local_img_path = self.vault.save_attachment(str(local_cache_img), dest_name)
                        if not transcript:
                            try:
                                transcript = self.ocr.transcribe(
                                    str(local_cache_img),
                                    context_prompt=f"Viwoods Daily app page for {date_str}",
                                    force=force
                                )
                            except OCRError:
                                page_failed = True
                    elif not transcript:
                        page_failed = True

                pages_data.append({
                    "pageNo": page_no,
                    "local_image_path": local_img_path,
                    "transcript": transcript
                })

            if not pages_data:
                if page_failed:
                    self.ocr.flush_cache()
                    self.incomplete.append(f"Daily app: {date_str}")
                    print(f"Daily app entry {date_str}: a page could not be downloaded or "
                          f"transcribed; it will be retried on the next sync.")
                continue

            inferred_tasks = None
            if getattr(self.config, "infer_tasks", False):
                # The "todo" pseudo-page is already the app's own structured
                # to-do list, so only mine the handwritten note pages here.
                combined_text = "\n\n".join(
                    p["transcript"] for p in pages_data
                    if p.get("transcript") and p.get("pageNo") != "todo"
                )
                if combined_text.strip():
                    if progress_cb:
                        progress_cb(f"Inferring tasks for Daily app {date_str}...", 0.93)
                    inferred_tasks = self.ocr.infer_tasks(combined_text, force=force)

            written = self.vault.sync_daily_journal(
                date_str, pages_data, note_uuid="daily-app", inferred_tasks=inferred_tasks
            )
            if written is None:
                # No daily note for this date and create_missing_daily_notes is off.
                continue

            if page_failed:
                # Written with what worked, but left unrecorded so the next
                # sync retries it (see sync_notebook).
                self.ocr.flush_cache()
                self.incomplete.append(f"Daily app: {date_str}")
                print(f"Daily app entry {date_str}: a page could not be downloaded or "
                      f"transcribed; it will be retried on the next sync.")
                continue

            new_attachments = [
                os.path.basename(p["local_image_path"])
                for p in pages_data
                if p.get("local_image_path")
            ]
            old_attachments = cached_entry.get("attachments") or []
            stale_attachments = [name for name in old_attachments if name not in new_attachments]
            if stale_attachments:
                self.vault.remove_attachment_files(stale_attachments)

            self.state["notes"][cache_key] = {
                "name": f"Daily app: {date_str}",
                "app_type": "daily",
                "last_modified": latest_mod,
                "fingerprint": current_fp,
                "attachments": new_attachments,
                "pages_count": len(pages_data),
                "synced_at": datetime.now().isoformat()
            }
            self._dirty_notes.add(cache_key)
            self._save_state()
            self.ocr.flush_cache()
            synced += 1

            if progress_cb:
                progress_cb(f"Finished Daily app entry: {date_str}", 0.95)

        if notes_ok and todos_ok and getattr(self.config, "remove_deleted_notebooks", True):
            for cache_key, entry in list(self.state["notes"].items()):
                if entry.get("app_type") != "daily" or not cache_key.startswith("daily:"):
                    continue
                date_str = cache_key.split(":", 1)[1]
                if not (start_str <= date_str <= end_str) or date_str in by_date:
                    continue
                item_info = {"uuid": cache_key, "name": f"Daily app: {date_str}", "folder": "Daily"}
                if dry_run:
                    self.planned.append({**item_info, "app_type": "daily", "reason": "deleted"})
                    continue
                self.vault.remove_daily_block(date_str, uuid="daily-app")
                self.vault.remove_attachment_files(entry.get("attachments") or [])
                del self.state["notes"][cache_key]
                self._dirty_notes.discard(cache_key)
                self._removed_notes.add(cache_key)
                self._save_state()
                self.removed.append(item_info)

        if getattr(self.config, "daily_todo_list", False):
            self._update_daily_todo_list(
                now=now,
                start=start,
                start_str=start_str,
                days_back=days_back,
                todo_items=todo_items,
                todos_ok=todos_ok,
                force=force,
                dry_run=dry_run,
                resolved_this_run=resolved_this_run,
            )

        if not self._in_sync_all and progress_cb:
            verb = "would be updated" if dry_run else "updated"
            if dry_run:
                updated_count = sum(1 for p in self.planned if p.get("reason") != "deleted")
                removed_count = sum(1 for p in self.planned if p.get("reason") == "deleted")
            else:
                updated_count = synced
                removed_count = len(self.removed)
            summary = f"Daily sync completed! {updated_count} entry/entries {verb}."
            if removed_count:
                rverb = "would be removed" if dry_run else "removed"
                summary += f" {removed_count} deleted on the device, {rverb} from the vault."
            if self.incomplete:
                summary += f" {len(self.incomplete)} incomplete, will retry next sync."
            if self.vault.skipped_dates:
                summary += (f" {len(self.vault.skipped_dates)} date(s) had no daily note "
                            f"to fill in (create_missing_daily_notes is off).")
            progress_cb(summary, 1.0)

        return synced

    def _update_daily_todo_list(
        self,
        now: datetime,
        start: datetime,
        start_str: str,
        days_back: int,
        todo_items: List[Dict[str, Any]],
        todos_ok: bool,
        force: bool = False,
        dry_run: bool = False,
        resolved_this_run: Optional[set] = None,
    ) -> None:
        """
        Rebuilds <mirror>/To-dos.md from all open, undeleted Daily app to-dos
        across the regular window plus an older lookback slice (365 days, or
        earlier if an older open to-do was seen previously). Never overwrites
        the note when any to-do fetch failed or when the file isn't managed
        by InkBridge.
        """
        if not todos_ok:
            return

        wide_days = max(DAILY_TODO_LOOKBACK_DAYS, max(0, days_back))
        wide_start_str = (now - timedelta(days=wide_days)).strftime("%Y-%m-%d")
        recorded_oldest = _normalize_daily_date(self.state.get("oldest_open_todo_date"))
        if recorded_oldest and recorded_oldest < wide_start_str:
            wide_start_str = recorded_oldest

        older_todo_items: List[Dict[str, Any]] = []
        if wide_start_str < start_str:
            older_end_str = (start - timedelta(days=1)).strftime("%Y-%m-%d")
            try:
                older_todo_items = self.client.get_daily_list(
                    wide_start_str, older_end_str, app_type=2
                )
            except AuthError:
                raise
            except Exception as e:
                print(f"Error fetching older Daily app to-dos: {e}")
                self.incomplete.append(f"Daily app to-dos (older lookback fetch failed: {e})")
                return

        if dry_run:
            if not self.vault.can_write_daily_todo_list():
                self.incomplete.append(
                    "To-dos.md already exists and was not created by InkBridge; leaving it untouched."
                )
                return
            self.planned.append({
                "uuid": "daily-todo-list",
                "name": "To-dos.md",
                "folder": "Daily",
                "app_type": "daily",
                "reason": "update" if self.vault.daily_todo_list_path().exists() else "new",
            })
            return

        if not self.vault.can_write_daily_todo_list():
            target = self.vault.daily_todo_list_path()
            print(
                f"Warning: {target} already exists and was not created by InkBridge; "
                "leaving it untouched."
            )
            self.incomplete.append(
                "To-dos.md already exists and was not created by InkBridge; leaving it untouched."
            )
            return

        # Combine older lookback + regular window; prefer the recent window on id collision.
        merged_todos: List[Dict[str, Any]] = []
        seen_by_id: Dict[str, int] = {}
        for item in older_todo_items + todo_items:
            raw_id = item.get("id")
            if raw_id not in (None, ""):
                key = str(raw_id)
                if key in seen_by_id:
                    merged_todos[seen_by_id[key]] = item
                    continue
                seen_by_id[key] = len(merged_todos)
            merged_todos.append(item)

        open_by_date: Dict[str, List[Dict[str, Any]]] = {}
        for item in merged_todos:
            if _is_truthy_flag(item.get("isDelete")) or _is_truthy_flag(item.get("isFinish")):
                continue
            date_str = _normalize_daily_date(item.get("date"))
            if not date_str:
                continue
            open_by_date.setdefault(date_str, []).append(item)

        grouped: List[Tuple[str, List[Dict[str, Any]]]] = []
        unreadable_dates: List[str] = []
        for date_str in sorted(open_by_date):
            resolved_items, had_failure = self._resolve_daily_todo_items(
                open_by_date[date_str],
                date_str,
                force=force,
                include_unreadable=True,
                resolved_this_run=resolved_this_run,
            )
            if had_failure:
                unreadable_dates.append(date_str)
            if resolved_items:
                grouped.append((date_str, resolved_items))

        if unreadable_dates:
            self.incomplete.append(
                f"Daily app to-dos: handwritten item(s) could not be read for "
                f"{', '.join(unreadable_dates)} and will be retried on the next sync."
            )

        self.vault.write_daily_todo_list(grouped)

        new_oldest = min(open_by_date) if open_by_date else None
        if self.state.get("oldest_open_todo_date") != new_oldest:
            self.state["oldest_open_todo_date"] = new_oldest
            self._oldest_open_todo_dirty = True

        todo_cache = self.state.setdefault("daily_todos", {})
        for cached_key in list(todo_cache):
            if cached_key not in seen_by_id:
                todo_cache.pop(cached_key, None)
                self._dirty_todos.discard(cached_key)
                self._removed_todos.add(cached_key)

        self.ocr.flush_cache()
        if self._dirty_todos or self._removed_todos or self._oldest_open_todo_dirty:
            self._save_state()
