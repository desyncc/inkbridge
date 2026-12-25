import json
from typing import Optional
from pydantic import BaseModel, ValidationError

from .jsonstore import update_json, write_json_atomic
from .paths import command, data_path, restrict_permissions

CONFIG_PATH = data_path("config.json")

# Salt the official Viwoods app mixes into every request's MD5 signature
# (see client.sign_data). It's baked into that app for all users, not an
# account secret, so shipping it here doesn't expose anything of yours.
REQUEST_SIGNING_SALT = "O9EfpIx4g9o8TKuCv2n5msBHucSrAf"

NO_TOKEN_MESSAGE = (
    f"No Viwoods token configured. Run `{command('login')}`, or paste your "
    "Access-Token from cloud.viwoods.com into the Settings tab of the web dashboard, "
    f"or add it to {CONFIG_PATH} as \"token\"."
)


class Config(BaseModel):
    # Viwoods Cloud Auth
    token: str = ""
    machine_number: str = ""
    machine_model: str = "web"
    device_name: str = "AiPaper"
    api_base_url: str = "https://api.viwoods.com"
    # Fixed salt the official app uses to sign every request (see
    # REQUEST_SIGNING_SALT below); not a per-user secret, so this default is
    # correct for everyone and never needs to change.
    secret_key: str = REQUEST_SIGNING_SALT

    # Obsidian Vault Settings
    vault_path: str = r"C:\Users\You\Obsidian"
    vault_mirror_folder: str = "99 - Viwoods"
    vault_attachments_folder: str = "99 - Viwoods/Attachments"
    daily_folder: str = "10 - Journals"
    daily_heading: str = "# Transcribed text from AiPaper:"
    # Off by default: the first sync pulls weeks of Daily app entries, and
    # creating a note for each one would scatter files through a vault whose
    # daily notes may use another layout or template. Off leaves a missing
    # note alone, so Obsidian's own daily-note template (or Templater) creates
    # it first and the sync fills it in later.
    create_missing_daily_notes: bool = False
    # Use the vault's own Obsidian Daily notes settings (.obsidian/
    # daily-notes.json: folder, date format, template) instead of
    # daily_folder, when the vault has them.
    obsidian_daily_notes: bool = True
    # Notebook names like 04-05-2026 are read month-first (April 5) unless
    # this is set. Unambiguous names (13-04-2026) are always read correctly.
    day_first: bool = False

    # OCR Settings. "windows" only works on Windows, so it cannot be the default.
    ocr_engine: str = "ollama"  # "ollama", "lmstudio", "gemini", "windows"
    gemini_api_key: Optional[str] = ""
    gemini_model: str = "gemini-3.8-flash"
    lmstudio_url: str = "http://localhost:1234/v1"
    lmstudio_model: str = "qwen2.5-vl-7b-instruct"
    lmstudio_api_key: Optional[str] = ""  # for a hosted OpenAI-compatible service, e.g. OpenRouter
    ollama_url: str = "http://localhost:11434"
    ollama_model: str = "qwen3.5:9b"
    ollama_think: bool = False
    # How long Ollama keeps the model in memory after a call, as an Ollama duration ("30s", "5m",
    # "0" = unload at once). "" leaves Ollama's own default (5 minutes).
    ollama_keep_alive: str = ""
    # Syncs (the daemon, and any sync started from the dashboard) wait while the GPU's utilisation
    # is at or above this percent, so they don't compete with a game. 0 = never wait. AMD only
    # (sysfs gpu_busy_percent); elsewhere it never blocks.
    gpu_busy_limit: int = 0

    # Auto-tagging: asks the active OCR engine's model to suggest Obsidian
    # tags from a notebook's transcribed text. Off by default since it adds
    # an extra model call per notebook.
    infer_tags: bool = False
    max_inferred_tags: int = 6

    # Auto-tasks: asks the active OCR engine's model to pull action items out
    # of a notebook's transcribed text into a "Viwoods Tasks" callout. Off by
    # default since it adds an extra model call per notebook.
    infer_tasks: bool = False
    max_inferred_tasks: int = 10

    # Sync Preferences
    auto_sync_interval: int = 0  # 0 = disabled, >0 = minutes (serve mode)
    download_recordings: bool = True  # save meeting audio into the attachments folder
    max_pages_per_notebook: int = 50  # Cap on large imported PDF planners
    daily_app_days_back: int = 30  # How far back to pull Daily app pages/to-dos
    # Maintain one consolidated note ("To-dos.md") at the top of
    # vault_mirror_folder listing all open, undeleted Daily app to-dos across
    # dates (oldest first). Overwritten on each sync; off by default.
    daily_todo_list: bool = False
    # Keep the vault a 1:1 mirror of the device: a notebook (or folder) deleted
    # on the tablet is deleted from the vault, with its images and the copies
    # of it in daily notes, on the next full sync. Off leaves them in place.
    remove_deleted_notebooks: bool = True
    # Safety net for the above: a sync that would delete more than this many
    # notebooks, or more than half of a small library, deletes nothing and
    # asks for confirmation (sync --confirm-deletions) instead. It guards
    # against a bad listing from the cloud or a wrong account. 0 = no check.
    max_deletions_per_sync: int = 10
    # Where an unattended sync (the daemon, the dashboard's auto-sync) sends an alert when it
    # needs you: an expired sign-in, a missing vault, repeated failures, deletions held back.
    # An ntfy topic URL (https://ntfy.sh/your-secret-topic) or a Discord/Slack webhook. It is
    # a secret: anyone with a public ntfy topic's name can read it. Empty = no alerts.
    notify_url: str = ""


# Gemini models Google has shut down, which InkBridge once used as its
# default. A config still naming one can only fail, so it gets the current
# default instead; a model the user picked themselves is left alone.
RETIRED_GEMINI_DEFAULTS = {"gemini-2.0-flash"}


class ConfigError(RuntimeError):
    """config.json exists but cannot be used as it stands."""


def load_config() -> Config:
    if not CONFIG_PATH.exists():
        cfg = Config()
        save_config(cfg)
        return cfg

    # It holds the Viwoods token and the Gemini key; files written by older
    # versions were readable by every user on the machine.
    restrict_permissions(CONFIG_PATH, 0o600)

    # A config that fails to load is reported, never replaced with defaults:
    # it holds the user's token, and one hand-editing typo must not erase it.
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    except json.JSONDecodeError as e:
        hint = ""
        if "escape" in e.msg:
            hint = (" Windows paths need doubled backslashes (C:\\\\Users\\\\You) "
                    "or forward slashes (C:/Users/You).")
        raise ConfigError(
            f"{CONFIG_PATH} is not valid JSON: {e.msg} at line {e.lineno}, "
            f"column {e.colno}.{hint} Fix the file, or delete it to start over."
        ) from e
    except OSError as e:
        raise ConfigError(f"Could not read {CONFIG_PATH}: {e}") from e

    if not isinstance(data, dict):
        raise ConfigError(f"{CONFIG_PATH} must contain a JSON object ({{...}}).")

    # Configs written before create_missing_daily_notes existed got the old
    # behavior (always create); keep it rather than flipping it silently.
    data.setdefault("create_missing_daily_notes", True)
    # Same for reading Obsidian's Daily notes settings: a config from before
    # it existed keeps using daily_folder until the user switches it on.
    data.setdefault("obsidian_daily_notes", False)

    if data.get("gemini_model") in RETIRED_GEMINI_DEFAULTS:
        data["gemini_model"] = Config.model_fields["gemini_model"].default

    # Drop keys from older versions (e.g. the removed mirror_daily) so an
    # existing config file still loads.
    known = set(Config.model_fields)
    try:
        return Config(**{k: v for k, v in data.items() if k in known})
    except ValidationError as e:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in e.errors()
        )
        raise ConfigError(f"{CONFIG_PATH} has invalid settings: {problems}") from e


def save_token(token: str) -> None:
    """
    Writes just the token into config.json, leaving every other setting as it is on disk. A
    long-running process holds an older copy of the config, so saving all of it would undo
    edits made since it started.
    """
    if CONFIG_PATH.exists():
        update_json(CONFIG_PATH, lambda data: data.update(token=token))


def save_config(cfg: Config) -> None:
    # Atomic, so an interrupted write can't leave a truncated config behind.
    write_json_atomic(CONFIG_PATH, cfg.model_dump())
