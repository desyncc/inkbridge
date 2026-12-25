import os
import re
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .config import CONFIG_PATH, Config
from .obsidian import DailyNoteSettings, format_moment, read_daily_note_settings, render_template

_MIRROR_ID_RE = re.compile(r"""^resource_id:\s*["']([^"']+)["']""", re.MULTILINE)
DAILY_TODO_LIST_FILENAME = "To-dos.md"
_MANAGED_TODO_RE = re.compile(r"""^inkbridge_note:\s*["']?daily-todo-list["']?\s*$""", re.MULTILINE)

# Delimiters for the block Viwoods owns inside a daily note. Everything
# outside START/END is the user's and is never touched. They are Obsidian's
# native %% %% comments: invisible in Reading view, dimmed (not hidden) in the
# editor, where they show which part InkBridge owns.
VIWOODS_START = "%% viwoods:start %%"
VIWOODS_END = "%% viwoods:end %%"

# A daily note can be fed by more than one notebook, so each notebook gets
# its own sub-block keyed by uuid and is updated independently.
def _note_start_marker(uuid: str) -> str:
    return f"%% viwoods:note {uuid} %%"


def _note_end_marker(uuid: str) -> str:
    return f"%% viwoods:note-end {uuid} %%"


# Notes written before markers switched from HTML comments to %% %% still
# carry the old form. Upgrade them in place on the next sync so they don't
# linger as visible clutter or grow an orphaned duplicate block.
_LEGACY_MARKER_PATTERNS = [
    (re.compile(r"<!--\s*viwoods:note-end\s+(\S+?)\s*-->"), lambda m: _note_end_marker(m.group(1))),
    (re.compile(r"<!--\s*viwoods:note\s+(\S+?)\s*-->"), lambda m: _note_start_marker(m.group(1))),
    (re.compile(r"<!--\s*viwoods:start\s*-->"), lambda m: VIWOODS_START),
    (re.compile(r"<!--\s*viwoods:end\s*-->"), lambda m: VIWOODS_END),
]


def _normalize_legacy_markers(content: str) -> str:
    for pattern, replace in _LEGACY_MARKER_PATTERNS:
        content = pattern.sub(replace, content)
    return content


def _note_block(uuid: str, body: str) -> str:
    return f"{_note_start_marker(uuid)}\n{body.strip()}\n{_note_end_marker(uuid)}"


def _upsert_note_block(section: str, uuid: str, body: str) -> str:
    """Replaces this notebook's sub-block inside the section, or appends it."""
    start_marker = _note_start_marker(uuid)
    end_marker = _note_end_marker(uuid)
    block = _note_block(uuid, body)

    start_idx = section.find(start_marker)
    if start_idx != -1:
        end_idx = section.find(end_marker, start_idx)
        if end_idx != -1:
            tail = section[end_idx + len(end_marker):]
            return (section[:start_idx] + block + tail).strip("\n")
        # Dangling start marker (hand-edited): rewrite to the end of the section.
        return (section[:start_idx] + block).strip("\n")

    existing = section.strip("\n")
    if existing:
        return f"{existing}\n\n{block}"
    return block


# A second, separate marked region sits right under the heading, above the
# per-notebook transcript blocks, so inferred tasks stay visible without
# scrolling past the transcripts to find them. It reuses the same per-uuid
# sub-block scheme as the notes region above (%% viwoods:note <uuid> %%),
# just scoped to this region's own start/end markers instead.
VIWOODS_TASKS_START = "%% viwoods:tasks-start %%"
VIWOODS_TASKS_END = "%% viwoods:tasks-end %%"


def _task_callout(tasks: List[str]) -> str:
    lines = ["> [!todo] Viwoods Tasks"] + [f"> - [ ] {task}" for task in tasks]
    return "\n".join(lines)


def _remove_note_block(section: str, uuid: str) -> str:
    """Strips this uuid's sub-block from the section entirely, if present."""
    start_marker = _note_start_marker(uuid)
    end_marker = _note_end_marker(uuid)
    start_idx = section.find(start_marker)
    if start_idx == -1:
        return section
    end_idx = section.find(end_marker, start_idx)
    if end_idx == -1:
        return section[:start_idx].strip("\n")
    return (section[:start_idx] + section[end_idx + len(end_marker):]).strip("\n")


# Finds every notebook sub-block in a daily note, current or legacy form.
_NOTE_MARKER_RE = re.compile(r"(?:%% viwoods:note|<!--\s*viwoods:note)\s+(\S+?)\s*(?:%%|-->)")


def _remove_from_region(content: str, start: str, end: str, uuid: str, drop_if_empty: bool) -> str:
    """
    Removes `uuid`'s sub-block from the region between `start` and `end`,
    leaving the rest of the note byte-for-byte alone. An emptied region is
    dropped entirely when `drop_if_empty` (the tasks region), otherwise its
    markers stay in place (the transcript region, which sits under the
    user's own heading).
    """
    s_idx = content.find(start)
    if s_idx == -1:
        return content
    e_idx = content.find(end, s_idx + len(start))
    if e_idx == -1:
        return content
    section = content[s_idx + len(start):e_idx]
    if _note_start_marker(uuid) not in section:
        return content

    new_section = re.sub(r"\n{3,}", "\n\n", _remove_note_block(section, uuid))
    before, after = content[:s_idx], content[e_idx + len(end):]
    if not new_section.strip():
        if drop_if_empty:
            return before + after.lstrip("\n")
        return before + start + "\n" + end + after
    return before + start + "\n" + new_section + "\n" + end + after


def _to_date_str(value: Any) -> Optional[str]:
    """Best-effort YYYY-MM-DD from an epoch (s or ms) or a timestamp string."""
    if isinstance(value, bool) or value in (None, "", 0):
        return None

    if isinstance(value, (int, float)):
        seconds = value / 1000 if value > 1e11 else value
        try:
            return datetime.fromtimestamp(seconds).strftime("%Y-%m-%d")
        except (OverflowError, OSError, ValueError):
            return None

    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return _to_date_str(int(text))
        for fmt, width in (("%Y-%m-%d %H:%M:%S", 19), ("%Y-%m-%dT%H:%M:%S", 19), ("%Y-%m-%d", 10)):
            try:
                return datetime.strptime(text[:width], fmt).strftime("%Y-%m-%d")
            except ValueError:
                continue
    return None


def _legacy_section_end(rest: str) -> int:
    """
    Offset in `rest` (the text following the target heading) where a legacy,
    marker-less injected section ends: the first heading line at any level or
    the first `---` rule. `#tag` lines are not headings.
    """
    offset = 0
    for line in rest.splitlines(keepends=True):
        stripped = line.rstrip("\r\n")
        if offset and (re.match(r"^#{1,6}[ \t]", stripped) or stripped.strip() == "---"):
            return offset
        offset += len(line)
    return len(rest)


class VaultNotFoundError(RuntimeError):
    """vault_path does not point at an existing directory."""


class ObsidianVault:
    def __init__(self, config: Config):
        self.config = config
        self.vault_dir = Path(os.path.expanduser(config.vault_path)).resolve()
        self.mirror_dir = self.vault_dir / config.vault_mirror_folder
        self.attachments_dir = self.vault_dir / config.vault_attachments_folder
        # Obsidian's own Daily notes settings (folder, date format, template)
        # take over from daily_folder when the vault has them and
        # obsidian_daily_notes is on, so notes land where Obsidian puts them.
        self.daily_settings: Optional[DailyNoteSettings] = None
        if getattr(config, "obsidian_daily_notes", False):
            self.daily_settings = read_daily_note_settings(self.vault_dir)
        folder = self.daily_settings.folder if self.daily_settings else config.daily_folder
        self.daily_dir = self.vault_dir / folder
        self._warned_template = False
        # Dates whose daily note didn't exist and wasn't created
        # (create_missing_daily_notes off), for the sync to report once.
        self.skipped_dates: set = set()
        # uuid -> daily notes holding its sub-block, built on first use per run.
        self._block_index: Optional[Dict[str, set]] = None
        # uuid -> mirror files carrying that resource_id, built on first use per run.
        self._mirror_index: Optional[Dict[str, set]] = None

    def begin_run(self) -> None:
        """Resets the per-sync bookkeeping; call at the start of each sync."""
        self.skipped_dates.clear()
        self._block_index = None
        self._mirror_index = None

        # Directories are created at write time (save_attachment,
        # mirror_notebook, sync_daily_journal), not here: instantiating the
        # vault with the unconfigured placeholder path must not litter the
        # working directory with a `C:\Users\You\Obsidian` tree (the default
        # config is a Windows path, and the dashboard builds a vault object
        # on every /api/status call).

    def require_exists(self) -> None:
        """
        Refuses to sync into a vault that isn't there. Without this, an
        unconfigured install writes the whole mirror into the placeholder
        path (on Linux/macOS, a folder in the working directory literally
        named after the Windows placeholder path).
        """
        if self.vault_dir.is_dir():
            return
        if self.config.vault_path == Config.model_fields["vault_path"].default:
            reason = "vault_path is still the placeholder"
        else:
            reason = f"no folder exists at {self.vault_dir}"
        raise VaultNotFoundError(
            f"Obsidian vault not found: {reason}. Set vault_path to your vault's "
            f"folder in the dashboard's Settings tab or in {CONFIG_PATH}."
        )

    def _sanitize_filename(self, name: str, max_length: int = 60) -> str:
        """
        Sanitizes a filename for Windows filesystem and Obsidian link
        compatibility. Truncation applies to the stem only, so a file
        extension is never cut off.
        """
        clean = re.sub(r'[\r\n\t]+', ' ', name)
        stem, ext = os.path.splitext(clean)
        if not re.fullmatch(r"\.[A-Za-z0-9]{1,8}", ext):
            stem, ext = clean, ""

        stem = re.sub(r'[<>:"/\\|?*]', '_', stem).strip(". ")
        budget = max(1, max_length - len(ext))
        if len(stem) > budget:
            stem = stem[:budget].rstrip()

        return (stem or "Untitled") + ext

    def attachment_filename(
        self,
        note_name: str,
        uuid: str,
        page_no: Any,
        ext: str = ".png",
        kind: str = "p",
        title_limit: int = 40
    ) -> str:
        """
        Builds `<title>_<uuid8>_p<n>.png` (or `_rec<n>` for audio), truncating
        the *title* first so the uuid, index and extension always survive.
        """
        safe_title = self._sanitize_filename(note_name, max_length=title_limit)
        return f"{safe_title}_{(uuid or 'nouuid')[:8]}_{kind}{page_no}{ext}"

    def get_attachment_obsidian_path(self, local_abs_path: str) -> str:
        """Converts an absolute attachment path to Obsidian [[wiki-link]] relative format."""
        rel = os.path.relpath(local_abs_path, self.vault_dir).replace("\\", "/")
        return rel

    def save_attachment(self, src_file: str, dest_filename: str) -> str:
        """Copies an image/audio to the vault attachments directory and returns its absolute path."""
        # Generous limit: the caller has already budgeted the title, and the
        # uuid/page suffix must not be clipped.
        safe_name = self._sanitize_filename(dest_filename, max_length=100)
        self.attachments_dir.mkdir(parents=True, exist_ok=True)
        dest_path = self.attachments_dir / safe_name
        shutil.copy2(src_file, dest_path)
        return str(dest_path)

    # --- Mirror bookkeeping --------------------------------------------------

    def _mirror_files_by_id(self) -> Dict[str, set]:
        """Maps notebook uuid -> the mirror files that name it in their frontmatter."""
        if self._mirror_index is None:
            index: Dict[str, set] = {}
            if self.mirror_dir.is_dir():
                for path in sorted(self.mirror_dir.rglob("*.md")):
                    if any(part.startswith(".") for part in path.relative_to(self.mirror_dir).parts):
                        continue
                    try:
                        with open(path, "r", encoding="utf-8") as f:
                            head = f.read(1000)
                    except (OSError, UnicodeDecodeError):
                        continue
                    if not head.startswith("---"):
                        continue
                    found = _MIRROR_ID_RE.search(head)
                    if found:
                        index.setdefault(found.group(1), set()).add(path)
            self._mirror_index = index
        return self._mirror_index

    def find_mirror_files(self, uuid: str) -> List[Path]:
        """Every mirror file written for `uuid`, wherever it now sits."""
        return sorted(p for p in self._mirror_files_by_id().get(uuid, set()) if p.is_file())

    def mirror_target(self, rel_folder_path: str, notebook_name: str, uuid: str) -> Path:
        """Where `uuid`'s mirror file belongs: <mirror>/<folder>/<title>.md."""
        clean_rel = rel_folder_path.strip("/\\")
        target_dir = self.mirror_dir / clean_rel if clean_rel else self.mirror_dir
        safe_title = self._sanitize_filename(notebook_name)
        target_file = target_dir / f"{safe_title}.md"

        # If a file with this title exists for a different note UUID, disambiguate with short uuid
        if target_file.exists():
            try:
                with open(target_file, "r", encoding="utf-8") as f:
                    content_head = f.read(500)
                if f'resource_id: "{uuid}"' not in content_head and f"resource_id: '{uuid}'" not in content_head:
                    target_file = target_dir / f"{safe_title} ({uuid[:6]}).md"
            except Exception:
                pass
        return target_file

    def remove_mirror_files(self, uuid: str, keep: Optional[Path] = None) -> List[Path]:
        """
        Deletes `uuid`'s mirror files except `keep`, then any folders that
        leaves empty. Returns the files removed.
        """
        keep_resolved = keep.resolve() if keep else None
        removed = []
        for path in self.find_mirror_files(uuid):
            if keep_resolved and path.resolve() == keep_resolved:
                continue
            try:
                path.unlink()
            except OSError as e:
                print(f"Could not remove {path}: {e}")
                continue
            self._mirror_files_by_id().get(uuid, set()).discard(path)
            self._prune_empty_dirs(path.parent)
            removed.append(path)
        return removed

    def _prune_empty_dirs(self, directory: Path) -> None:
        """Removes `directory` and its parents while empty, stopping at the mirror root."""
        mirror = self.mirror_dir.resolve()
        current = directory.resolve()
        while current != mirror and mirror in current.parents:
            try:
                current.rmdir()
            except OSError:
                break
            current = current.parent

    def remove_attachments(self, uuid: str, keep: Iterable[str] = (), kinds: Iterable[str] = ("p", "rec")) -> List[Path]:
        """
        Deletes the page images / recordings saved for `uuid` (see
        attachment_filename) whose file name is not in `keep`. Returns them.
        """
        if not self.attachments_dir.is_dir():
            return []
        keep_names = set(keep)
        pattern = re.compile(
            rf"_{re.escape((uuid or 'nouuid')[:8])}_(?:{'|'.join(map(re.escape, kinds))})\d+\.[A-Za-z0-9]+$"
        )
        removed = []
        for path in sorted(self.attachments_dir.iterdir()):
            if path.is_file() and pattern.search(path.name) and path.name not in keep_names:
                try:
                    path.unlink()
                except OSError as e:
                    print(f"Could not remove {path}: {e}")
                    continue
                removed.append(path)
        return removed

    def remove_attachment_files(self, filenames: Iterable[str]) -> List[Path]:
        """Removes specific attachment files by basename inside attachments_dir."""
        if not self.attachments_dir.is_dir():
            return []
        removed = []
        for raw_name in filenames:
            if not raw_name or not isinstance(raw_name, str):
                continue
            name = os.path.basename(raw_name)
            if name != raw_name or name in (".", ".."):
                continue
            path = self.attachments_dir / name
            if path.is_file():
                try:
                    path.unlink()
                except OSError as e:
                    print(f"Could not remove {path}: {e}")
                    continue
                removed.append(path)
        return removed

    def mirror_notebook(
        self,
        rel_folder_path: str,
        notebook_name: str,
        uuid: str,
        pages_data: List[Dict[str, Any]],
        metadata: Optional[Dict[str, Any]] = None
    ) -> Path:
        """
        Creates or updates a mirrored notebook file in the vault:
        e.g., <vault>/Viwoods/Paper/Projects/MyNotes.md
        """
        if metadata is None:
            metadata = {}

        target_file = self.mirror_target(rel_folder_path, notebook_name, uuid)
        target_file.parent.mkdir(parents=True, exist_ok=True)
        safe_title = self._sanitize_filename(notebook_name)

        updated_str = datetime.now().strftime("%Y-%m-%d %H:%M")

        # Creation time comes from the folder listing (the detail payload has
        # none); fall back to last-modified, then to today.
        created_str = None
        for key in ("created_time", "createTime", "createdAt", "create_time", "creationTime"):
            created_str = _to_date_str(metadata.get(key))
            if created_str:
                break
        if not created_str:
            created_str = _to_date_str(metadata.get("lastModifiedTime"))
        if not created_str:
            created_str = datetime.now().strftime("%Y-%m-%d")

        total_available = metadata.get("total_pages_available") or len(pages_data)
        page_cap = metadata.get("page_cap") or 0
        pages_dropped = max(0, int(total_available) - len(pages_data))

        base_tags = ["viwoods", "notebook"]
        inferred_tags = [t for t in (metadata.get("inferred_tags") or []) if t not in base_tags]

        # Build Markdown content
        frontmatter = [
            "---",
            f"title: \"{safe_title}\"",
            f"created: \"{created_str}\"",
            f"updated: \"{updated_str}\"",
            "tags:",
            *(f"  - {tag}" for tag in base_tags + inferred_tags),
            f"device: \"{self.config.machine_model}\"",
            f"resource_id: \"{uuid}\"",
            f"total_pages: {len(pages_data)}",
            f"total_pages_available: {total_available}",
            "transcribed: true",
            "---",
            ""
        ]

        body = [f"# {safe_title}", ""]

        inferred_tasks = metadata.get("inferred_tasks") or []
        if inferred_tasks:
            body.append("> [!todo] Viwoods Tasks")
            for task in inferred_tasks:
                body.append(f"> - [ ] {task}")
            body.append("")

        if pages_dropped:
            body.append(
                f"> [!warning] {len(pages_data)} of {total_available} pages synced, "
                f"cap = max_pages_per_notebook ({page_cap}). Raise the cap to sync the rest."
            )
            body.append("")

        if not pages_data:
            body.append("*[Empty notebook or collection]*\n")

        for idx, p in enumerate(pages_data, start=1):
            page_no = p.get("pageNo", idx)
            body.append(f"## Page {page_no}")

            img_path = p.get("local_image_path")
            if img_path and os.path.exists(img_path):
                wiki_link = self.get_attachment_obsidian_path(img_path)
                body.append(f"![[{wiki_link}]]")
                body.append("")

            transcript = p.get("transcript", "").strip()
            if transcript:
                if img_path:
                    body.append("### 📝 Transcription")
                body.append(transcript)
                body.append("")
            elif not img_path:
                body.append("*[Blank page]*")
                body.append("")

            body.append("---")
            body.append("")

        # Append recordings if any
        recordings = metadata.get("recordings", [])
        if recordings:
            body.append("## 🎙️ Audio Recordings")
            for r in recordings:
                rec_name = r.get("recordingName", "Audio Clip")
                rec_path = r.get("local_audio_path")
                if rec_path:
                    rec_link = self.get_attachment_obsidian_path(rec_path)
                    body.append(f"- **{rec_name}**: ![[{rec_link}]]")
                transcript_text = r.get("transcriptText", "").strip()
                if transcript_text:
                    body.append(f"  > 🗣️ *Transcript*: {transcript_text}")
            body.append("")

        full_content = "\n".join(frontmatter + body)
        with open(target_file, "w", encoding="utf-8") as f:
            f.write(full_content)
        self._mirror_files_by_id().setdefault(uuid, set()).add(target_file)

        return target_file

    def render_journal_body(self, pages_data: List[Dict[str, Any]]) -> str:
        """Renders one notebook's pages into the markdown injected into a daily note."""
        lines_to_inject = []
        for idx, p in enumerate(pages_data, start=1):
            img_path = p.get("local_image_path")
            if img_path and os.path.exists(img_path):
                wiki_link = self.get_attachment_obsidian_path(img_path)
                lines_to_inject.append(f"![[{wiki_link}]]\n")

            transcript = (p.get("transcript") or "").strip()
            if transcript:
                lines_to_inject.append(f"{transcript}\n")

        return "\n".join(lines_to_inject).strip()

    def inject_journal_section(self, content: str, heading: str, uuid: str, body: str) -> str:
        """
        Injects `body` into `content` under `heading`, between explicit
        <!-- viwoods:start --> / <!-- viwoods:end --> markers, touching nothing
        outside them. Only the sub-block belonging to `uuid` is rewritten.
        """
        content = _normalize_legacy_markers(content)
        heading = heading.strip()
        match = re.search(rf"^{re.escape(heading)}[ \t]*$", content, re.MULTILINE)

        if not match:
            # Heading absent: append a fresh, fully marked section.
            section = _upsert_note_block("", uuid, body)
            prefix = content.rstrip("\n")
            separator = "\n\n---\n\n" if prefix else ""
            return f"{prefix}{separator}{heading}\n{VIWOODS_START}\n{section}\n{VIWOODS_END}\n"

        # Only the first occurrence of the heading is used; any later copy is
        # ordinary user content and is left alone.
        head_end = match.end()
        rest = content[head_end:]

        start_idx = rest.find(VIWOODS_START)
        end_idx = rest.find(VIWOODS_END, start_idx + len(VIWOODS_START)) if start_idx != -1 else -1

        if start_idx != -1 and end_idx != -1:
            gap = rest[:start_idx]
            section = rest[start_idx + len(VIWOODS_START):end_idx]
            tail = rest[end_idx + len(VIWOODS_END):]
            new_section = _upsert_note_block(section, uuid, body)
            return (
                content[:head_end] + gap + VIWOODS_START + "\n" +
                new_section + "\n" + VIWOODS_END + tail
            )

        # Legacy note: heading present but never marked. Wrap the region from
        # the heading up to the next heading / rule and take ownership of it.
        stop = _legacy_section_end(rest)
        tail = rest[stop:]
        new_section = _upsert_note_block("", uuid, body)
        rebuilt = (
            content[:head_end] + "\n" + VIWOODS_START + "\n" +
            new_section + "\n" + VIWOODS_END + "\n"
        )
        if tail.strip():
            rebuilt += "\n" + tail.lstrip("\n")
        return rebuilt

    def inject_tasks_section(self, content: str, heading: str, uuid: str, tasks: List[str]) -> str:
        """
        Upserts this source's Viwoods Tasks callout in a fixed region
        directly under `heading`, above the transcript sub-blocks that
        inject_journal_section manages. Call this AFTER inject_journal_section
        so the heading already exists to attach to. An empty `tasks` list
        removes this source's callout instead of leaving an empty stub, and
        the whole region is dropped once no source has any tasks left.
        """
        heading = heading.strip()
        match = re.search(rf"^{re.escape(heading)}[ \t]*$", content, re.MULTILINE)
        if not match:
            return content

        head_end = match.end()
        rest = content[head_end:]

        start_idx = rest.find(VIWOODS_TASKS_START)
        end_idx = rest.find(VIWOODS_TASKS_END, start_idx + len(VIWOODS_TASKS_START)) if start_idx != -1 else -1

        if start_idx != -1 and end_idx != -1:
            gap = rest[:start_idx]
            section = rest[start_idx + len(VIWOODS_TASKS_START):end_idx]
            tail = rest[end_idx + len(VIWOODS_TASKS_END):]
            new_section = (
                _upsert_note_block(section, uuid, _task_callout(tasks)) if tasks
                else _remove_note_block(section, uuid)
            )
            if not new_section.strip():
                return content[:head_end] + gap + tail
            return (
                content[:head_end] + gap + VIWOODS_TASKS_START + "\n" +
                new_section + "\n" + VIWOODS_TASKS_END + tail
            )

        if not tasks:
            return content

        block = _note_block(uuid, _task_callout(tasks))
        return (
            content[:head_end] + "\n" + VIWOODS_TASKS_START + "\n" +
            block + "\n" + VIWOODS_TASKS_END + "\n" + rest.lstrip("\n")
        )

    def _iter_daily_notes(self, pattern: str = "????-??-??.md"):
        """
        Yields the daily-note files below daily_dir, skipping the mirror
        folder and hidden folders (.obsidian, .trash): a mirrored notebook
        named by date is not a daily note.
        """
        if not self.daily_dir.is_dir():
            return
        mirror = self.mirror_dir.resolve()
        for path in sorted(self.daily_dir.rglob(pattern)):
            rel_parts = path.relative_to(self.daily_dir).parts[:-1]
            if any(part.startswith(".") for part in rel_parts):
                continue
            if path.resolve().is_relative_to(mirror):
                continue
            if path.is_file():
                yield path

    def remove_journal_block_elsewhere(self, uuid: str, keep: Optional[Path] = None) -> List[Path]:
        """
        Removes `uuid`'s sub-blocks (transcript and tasks) from every daily
        note except `keep`, so a notebook whose journal date changed doesn't
        leave a stale copy on the old day. Returns the notes it changed.
        """
        if self._block_index is None:
            self._block_index = {}
            # A custom Obsidian date format names notes differently, so look
            # at every note under the daily folder then.
            custom = self.daily_settings and self.daily_settings.format != "YYYY-MM-DD"
            for path in self._iter_daily_notes("*.md" if custom else "????-??-??.md"):
                try:
                    text = path.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError):
                    continue
                for found in _NOTE_MARKER_RE.findall(text):
                    self._block_index.setdefault(found, set()).add(path)

        keep_resolved = keep.resolve() if keep else None
        changed = []
        for path in sorted(self._block_index.get(uuid, set())):
            if keep_resolved and path.resolve() == keep_resolved:
                continue
            raw = path.read_bytes()
            newline = "\r\n" if b"\r\n" in raw else "\n"
            content = _normalize_legacy_markers(raw.decode("utf-8").replace("\r\n", "\n"))
            new_content = _remove_from_region(
                content, VIWOODS_TASKS_START, VIWOODS_TASKS_END, uuid, drop_if_empty=True)
            new_content = _remove_from_region(
                new_content, VIWOODS_START, VIWOODS_END, uuid, drop_if_empty=False)
            if new_content != content:
                with open(path, "w", encoding="utf-8", newline=newline) as f:
                    f.write(new_content)
                changed.append(path)

        self._block_index[uuid] = {keep} if keep else set()
        return changed

    def remove_daily_block(self, date_str: str, uuid: str = "daily-app") -> Optional[Path]:
        """
        Removes `uuid`'s sub-blocks (transcript and tasks) from ONLY the daily
        note for `date_str`. Safe for shared block ids like "daily-app".
        """
        path = self.find_daily_note(date_str)
        if path is None:
            return None
        try:
            raw = path.read_bytes()
        except OSError:
            return None
        newline = "\r\n" if b"\r\n" in raw else "\n"
        content = _normalize_legacy_markers(raw.decode("utf-8").replace("\r\n", "\n"))
        new_content = _remove_from_region(
            content, VIWOODS_TASKS_START, VIWOODS_TASKS_END, uuid, drop_if_empty=True)
        new_content = _remove_from_region(
            new_content, VIWOODS_START, VIWOODS_END, uuid, drop_if_empty=False)
        if new_content != content:
            with open(path, "w", encoding="utf-8", newline=newline) as f:
                f.write(new_content)
            if self._block_index is not None:
                self._block_index.get(uuid, set()).discard(path)
            return path
        return None

    def describe_daily_notes(self) -> Dict[str, str]:
        """Where daily notes are looked for, and which setting decided it."""
        folder = self.daily_dir.relative_to(self.vault_dir).as_posix()
        if self.daily_settings:
            return {"source": "obsidian", "folder": "" if folder == "." else folder,
                    "format": self.daily_settings.format,
                    "template": self.daily_settings.template}
        return {"source": "config", "folder": self.config.daily_folder,
                "format": "MMMM/YYYY-MM-DD", "template": ""}

    def daily_note_path(self, date_str: str) -> Path:
        """
        Where the daily note for `date_str` belongs: Obsidian's date format
        under its folder when its settings are in use, else
        <daily_folder>/<Month>/YYYY-MM-DD.md.
        """
        dt = datetime.strptime(date_str, "%Y-%m-%d")
        if self.daily_settings:
            rel = format_moment(dt, self.daily_settings.format).lstrip("/\\")
            return self.daily_dir / f"{rel}.md"
        return self.daily_dir / dt.strftime("%B") / f"{date_str}.md"

    def find_daily_note(self, date_str: str) -> Optional[Path]:
        """
        Finds the existing daily note for `date_str`: where daily_note_path
        says it belongs, then <daily>/YYYY-MM-DD.md, then a matching filename
        anywhere below <daily> (e.g. notes from before a format change).
        The mirror folder and hidden folders (.obsidian, .trash) are skipped,
        since a mirrored notebook named by date is not a daily note.
        """
        filename = f"{date_str}.md"
        candidates = [self.daily_dir / filename]
        expected: Optional[Path] = None
        try:
            expected = self.daily_note_path(date_str)
            candidates.insert(0, expected)
        except ValueError:
            pass
        for candidate in candidates:
            if candidate.is_file():
                return candidate

        if expected is not None and expected.name != filename:
            found = next(self._iter_daily_notes(expected.name), None)
            if found is not None:
                return found

        return next(self._iter_daily_notes(filename), None)

    def _new_daily_note_content(self, dt: datetime) -> str:
        """Obsidian's daily-note template, filled in, or "" when there is none."""
        template = self.daily_settings.template if self.daily_settings else ""
        if not template:
            return ""
        path = self.vault_dir / template
        if not path.suffix:
            path = path.with_suffix(".md")
        try:
            text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
        except OSError as e:
            if not self._warned_template:
                self._warned_template = True
                print(f"Warning: daily note template {path} could not be read ({e}); "
                      f"creating daily notes without it.")
            return ""
        return render_template(text, dt, self.daily_settings.format)

    def sync_daily_journal(
        self,
        date_str: str,
        pages_data: List[Dict[str, Any]],
        raw_meta: Optional[Dict[str, Any]] = None,
        note_uuid: Optional[str] = None,
        create_missing: Optional[bool] = None,
        inferred_tasks: Optional[List[str]] = None
    ) -> Optional[Path]:
        """
        Finds the user's daily note for `date_str` (see find_daily_note) and
        injects the transcribed text and page scans between explicit markers
        under the configured heading. A missing note is only created, at
        daily_note_path(), when create_missing_daily_notes is on; otherwise
        the date is recorded in skipped_dates and None is returned.
        """
        try:
            dt = datetime.strptime(date_str, "%Y-%m-%d")
        except ValueError:
            return None

        month_dir = self.daily_dir / dt.strftime("%B")  # e.g., "September"
        target_note = self.find_daily_note(date_str) or (
            self.daily_note_path(dt.strftime("%Y-%m-%d")) if self.daily_settings
            else month_dir / f"{date_str}.md"
        )

        uuid = note_uuid or "default"
        body = self.render_journal_body(pages_data)
        heading = self.config.daily_heading.strip()

        if target_note.exists():
            raw = target_note.read_bytes()
            newline = "\r\n" if b"\r\n" in raw else "\n"
            content = raw.decode("utf-8").replace("\r\n", "\n")

            new_content = self.inject_journal_section(content, heading, uuid, body)
            if inferred_tasks is not None:
                new_content = self.inject_tasks_section(new_content, heading, uuid, inferred_tasks)

            with open(target_note, "w", encoding="utf-8", newline=newline) as f:
                f.write(new_content)

            return target_note

        if create_missing is None:
            create_missing = getattr(self.config, "create_missing_daily_notes", False)
        if not create_missing:
            self.skipped_dates.add(date_str)
            return None

        if self.daily_settings:
            # Create it the way Obsidian would: its template (if any), then
            # the heading and marked block, added or filled in like any note.
            target_note.parent.mkdir(parents=True, exist_ok=True)
            content = self.inject_journal_section(
                self._new_daily_note_content(dt), heading, uuid, body)
            if inferred_tasks:
                content = self.inject_tasks_section(content, heading, uuid, inferred_tasks)
            with open(target_note, "w", encoding="utf-8") as f:
                f.write(content)
            return target_note

        # If the user hasn't created today's note yet, create it cleanly
        month_dir.mkdir(parents=True, exist_ok=True)
        section = _upsert_note_block("", uuid, body)
        tasks_region = ""
        if inferred_tasks:
            tasks_block = _note_block(uuid, _task_callout(inferred_tasks))
            tasks_region = f"{VIWOODS_TASKS_START}\n{tasks_block}\n{VIWOODS_TASKS_END}\n"
        template_content = (
            f"---\n"
            f"tags:\n"
            f"  - daily-journal\n"
            f"date: {date_str}\n"
            f"---\n\n"
            f"## 🗓️ Timeline\n\n"
            f"---\n\n"
            f"{heading}\n"
            f"{tasks_region}"
            f"{VIWOODS_START}\n"
            f"{section}\n"
            f"{VIWOODS_END}\n"
        )
        with open(target_note, "w", encoding="utf-8") as f:
            f.write(template_content)
        return target_note

    # --- Consolidated open to-do list ----------------------------------------

    def daily_todo_list_path(self) -> Path:
        """Where the consolidated open to-do note lives: <mirror>/To-dos.md."""
        return self.mirror_dir / DAILY_TODO_LIST_FILENAME

    def is_managed_daily_todo_list(self, path: Optional[Path] = None) -> bool:
        """True if `path` exists and carries InkBridge's daily-todo-list frontmatter marker."""
        target = path or self.daily_todo_list_path()
        try:
            with open(target, "r", encoding="utf-8") as f:
                head = f.read(2000)
        except (OSError, UnicodeDecodeError):
            return False
        if not head.startswith("---"):
            return False
        lines = head.splitlines()
        end_idx = None
        for idx, line in enumerate(lines[1:], start=1):
            if line.strip() == "---":
                end_idx = idx
                break
        if end_idx is None:
            return False
        frontmatter = "\n".join(lines[1:end_idx])
        return bool(_MANAGED_TODO_RE.search(frontmatter))

    def can_write_daily_todo_list(self) -> bool:
        """True if To-dos.md doesn't exist yet or was created by InkBridge."""
        target = self.daily_todo_list_path()
        return not target.exists() or self.is_managed_daily_todo_list(target)

    def write_daily_todo_list(
        self,
        open_todos_by_date: List[Tuple[str, List[Dict[str, Any]]]]
    ) -> Optional[Path]:
        """
        Rewrites <mirror>/To-dos.md with open, undeleted Daily app to-dos grouped
        oldest-first by date. Refuses to overwrite a file InkBridge didn't create.
        """
        target = self.daily_todo_list_path()
        if target.exists() and not self.is_managed_daily_todo_list(target):
            return None

        updated_str = datetime.now().strftime("%Y-%m-%d %H:%M")
        # Intentionally omits resource_id so notebook mirror indexing/pruning ignores it.
        lines = [
            "---",
            'title: "To-dos"',
            f'updated: "{updated_str}"',
            "tags:",
            "  - viwoods",
            "  - todos",
            'inkbridge_note: "daily-todo-list"',
            "---",
            "",
            "# Open To-dos",
            "",
            "> [!note] Managed by InkBridge",
            "> This note is overwritten on each sync. Check off or edit to-dos on your Viwoods tablet — changes made here will be replaced next time InkBridge syncs.",
            "",
        ]

        if not open_todos_by_date:
            lines.append("*No open to-dos.*")
            lines.append("")
        else:
            for date_str, items in open_todos_by_date:
                lines.append(f"## {date_str}")
                lines.append("")
                for item in items:
                    content = (item.get("content") or "").strip()
                    if not content:
                        continue
                    lines.append(f"- [ ] {content}")
                    remark = (item.get("remark") or "").strip()
                    if remark:
                        for remark_line in remark.splitlines():
                            cleaned = remark_line.strip()
                            if cleaned:
                                lines.append(f"  {cleaned}")
                lines.append("")

        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target.with_suffix(".md.tmp")
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                f.write("\n".join(lines))
            os.replace(tmp_path, target)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
        return target
