import functools
import inspect
import os
import re
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlparse

from .client import ViwoodsClient
from .config import Config
from .jsonstore import read_json, update_json
from .paths import command, data_path, restrict_permissions
from .ocr import OCREngine, OCRError
from .runlock import sync_run_lock
from .vault import ObsidianVault, _to_date_str

STATE_FILE = data_path("sync_state.json")
LOCAL_CACHE_DIR = data_path("cache")
RUN_LOCK_FILE = data_path("sync_run.lock")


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


EMPTY_STATE = {"notes": {}, "last_full_sync": None}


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
    data.setdefault("last_full_sync", None)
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
        last_full_sync = self.state.get("last_full_sync")

        def mutate(disk_state: dict) -> None:
            notes = disk_state.setdefault("notes", {})
            if not isinstance(notes, dict):
                notes = disk_state["notes"] = {}
            notes.update(dirty_notes)
            for uuid in removed_notes:
                notes.pop(uuid, None)
            # Never move last_full_sync backwards (ISO strings sort correctly).
            if last_full_sync and last_full_sync > (disk_state.get("last_full_sync") or ""):
                disk_state["last_full_sync"] = last_full_sync

        try:
            self.state = update_json(STATE_FILE, mutate, EMPTY_STATE)
            self._dirty_notes.clear()
            self._removed_notes.clear()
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
            daily_synced = self.sync_daily_app(force=force, progress_cb=progress_cb, dry_run=dry_run)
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
        Renders the Daily app's to-do items (type=2) as a checklist. Older
        payloads use level 0 for top-level and 100 for sub-items, while newer
        firmware sends 100 for every top-level item, so indent relative to the
        shallowest level present.
        """
        visible = [
            t for t in sorted(todos, key=_todo_sort_key)
            if (t.get("content") or "").strip()
        ]
        min_level = min((int(t.get("level") or 0) for t in visible), default=0)
        lines = []
        for t in visible:
            content = (t.get("content") or "").strip()
            indent = "  " if int(t.get("level") or 0) > min_level else ""
            checked = "x" if t.get("isFinish") else " "
            lines.append(f"{indent}- [{checked}] {content}")
        return "\n".join(lines)

    def _resolve_daily_todos(
        self,
        todos: List[Dict[str, Any]],
        date_str: str,
        force: bool = False,
    ) -> Tuple[str, bool]:
        """
        Resolves Daily app to-dos (type=2), downloading and transcribing
        handwritten items whose text only exists as an ink PNG (`url`) while
        `content` is empty.
        """
        had_failure = False
        resolved: List[Dict[str, Any]] = []

        for t in sorted(todos, key=_todo_sort_key):
            content = (t.get("content") or "").strip()
            img_url = (t.get("url") or "").strip()

            if not content and img_url:
                local_cache_img = LOCAL_CACHE_DIR / f"daily_todo_{t.get('id')}.png"
                try:
                    self.client.download_file(img_url, str(local_cache_img))
                except Exception as e:
                    print(f"Error downloading Daily app to-do for {date_str}: {e}")
                    had_failure = True
                    continue

                if local_cache_img.exists():
                    try:
                        raw = self.ocr.transcribe(
                            str(local_cache_img),
                            context_prompt=(
                                f"Single handwritten to-do item from Viwoods Daily app for {date_str}. "
                                "Return only the plain task text on one line without bullets or checkboxes."
                            ),
                            force=force,
                        )
                    except OCRError:
                        had_failure = True
                        continue

                    cleaned = re.sub(r"<think>.*?</think>", "", raw or "", flags=re.DOTALL)
                    cleaned = " ".join(line.strip() for line in cleaned.splitlines() if line.strip())
                    content = re.sub(
                        r"^(?:[-*•]\s*)?(?:\[[ xX]?\]\s*|[☐☑✓✔]\s*)?",
                        "",
                        cleaned,
                    ).strip()
                else:
                    had_failure = True
                    continue

            if not content:
                continue

            resolved.append({**t, "content": content})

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

        if days_back is None:
            days_back = getattr(self.config, "daily_app_days_back", 30)

        end = datetime.now()
        start = end - timedelta(days=max(0, days_back))
        start_str, end_str = start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d")

        if progress_cb:
            progress_cb(f"Scanning Daily app entries ({start_str} to {end_str})...", 0.05)

        try:
            note_items = self.client.get_daily_list(start_str, end_str, app_type=1)
        except Exception as e:
            print(f"Error fetching Daily app pages: {e}")
            note_items = []
        try:
            todo_items = self.client.get_daily_list(start_str, end_str, app_type=2)
        except Exception as e:
            print(f"Error fetching Daily app to-dos: {e}")
            todo_items = []

        # The API sometimes sends unpadded dates (2026-10-1), which would
        # never match the padded daily note's file name.
        def padded(date: str) -> str:
            try:
                return datetime.strptime(date, "%Y-%m-%d").strftime("%Y-%m-%d")
            except ValueError:
                return date

        by_date: Dict[str, Dict[str, list]] = {}
        for it in note_items:
            if it.get("isDelete") or not it.get("date"):
                continue
            by_date.setdefault(padded(it["date"]), {"notes": [], "todos": []})["notes"].append(it)
        for it in todo_items:
            if it.get("isDelete") or not it.get("date"):
                continue
            by_date.setdefault(padded(it["date"]), {"notes": [], "todos": []})["todos"].append(it)

        synced = 0
        for date_str, entries in sorted(by_date.items()):
            cache_key = f"daily:{date_str}"
            cached_mod = self.state["notes"].get(cache_key, {}).get("last_modified", 0)
            latest_mod = max(
                (it.get("lastModifiedTime") or 0 for it in entries["notes"] + entries["todos"]),
                default=0
            )

            if not force and cached_mod and latest_mod and latest_mod <= cached_mod:
                continue

            if dry_run:
                self.planned.append({
                    "uuid": cache_key,
                    "name": f"Daily app: {date_str}",
                    "folder": "Daily",
                    "app_type": "daily",
                    "reason": "new" if not cached_mod else "modified",
                })
                if progress_cb:
                    progress_cb(f"Would sync Daily app entry: {date_str}", 1.0)
                continue

            if progress_cb:
                progress_cb(f"Syncing Daily app entry for {date_str}...", 0.5)

            pages_data = []
            page_failed = False
            todo_block, todo_failed = self._resolve_daily_todos(
                entries["todos"], date_str, force=force
            )
            if todo_failed:
                page_failed = True
            if todo_block:
                pages_data.append({"pageNo": "todo", "local_image_path": "", "transcript": todo_block})

            for it in sorted(entries["notes"], key=lambda x: x.get("pageOrder") or 0):
                img_url = it.get("url")
                transcript = (it.get("content") or "").strip()
                local_img_path = ""

                if img_url:
                    local_cache_img = LOCAL_CACHE_DIR / f"daily_{it.get('id')}.png"
                    # This date changed since the last sync, so fetch fresh
                    # copies (see sync_notebook).
                    try:
                        self.client.download_file(img_url, str(local_cache_img))
                    except Exception as e:
                        print(f"Error downloading Daily app page for {date_str}: {e}")
                        page_failed = True

                    if local_cache_img.exists():
                        dest_name = self.vault.attachment_filename(
                            f"Daily {date_str}", str(it.get("id")), it.get("pageOrder") or 1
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
                    "pageNo": it.get("pageOrder") or 1,
                    "local_image_path": local_img_path,
                    "transcript": transcript
                })

            if not pages_data:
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

            self.state["notes"][cache_key] = {
                "name": f"Daily app: {date_str}",
                "app_type": "daily",
                "last_modified": latest_mod,
                "pages_count": len(pages_data),
                "synced_at": datetime.now().isoformat()
            }
            self._dirty_notes.add(cache_key)
            self._save_state()
            self.ocr.flush_cache()
            synced += 1

            if progress_cb:
                progress_cb(f"Finished Daily app entry: {date_str}", 1.0)

        return synced
