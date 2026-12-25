# InkBridge

[![Tests](https://github.com/desyncc/inkbridge/actions/workflows/tests.yml/badge.svg)](https://github.com/desyncc/inkbridge/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)

> Unofficial fan project. Not made by, affiliated with, or endorsed by Viwoods. If Viwoods ever wants this taken down just let me know and I'll take it down.

I got tired of my Viwoods AiPaper notes living on the tablet and nowhere else, so this syncs them into Obsidian. It pulls your notebooks and Daily app stuff from Viwoods Cloud, runs handwriting OCR (locally or through an API), and drops the results into mirrored markdown notes and your daily notes.

## What it looks like

A daily note from your own Obsidian template, with a handwritten page and its transcript filled in between the sections you already had:

<p align="center"><img src="docs/images/obsidian-daily-note.png" width="820" alt="A daily note in Obsidian showing user sections alongside a synced handwritten page and its transcript"></p>

Every notebook also gets mirrored under `99 - Viwoods/` in the same folders you use on the tablet, page scan above the transcript:

<p align="center"><img src="docs/images/obsidian-notebook.png" width="820" alt="A mirrored notebook in Obsidian with the handwritten page image above its transcription"></p>

And there's a local web dashboard that puts the scan next to the text so you can double check what the model thought you wrote or re-run OCR on just that page:

<p align="center"><img src="docs/images/ocr-studio.png" width="820" alt="The InkBridge dashboard showing a handwritten page beside its transcribed markdown"></p>

*All of those are from the offline demo with made up notes and fake handwriting. Run `python contrib/demo/run_demo.py` if you want to try it out without a tablet.*

## What it does

- Mirrors your tablet folders (`Paper`, `Meeting`, `Learning`, `Knowledge Base`, `Memo`) into `99 - Viwoods/`, and follows moves, renames, and deletions.
- Injects journal notebooks and Viwoods Daily app entries (pages, to-dos, and remarks) into your Obsidian daily notes between `%% viwoods:start %%` and `%% viwoods:end %%` comments so it never touches your own writing.
- Runs handwriting OCR through Ollama (the default, stays on your machine), Google Gemini, any OpenAI-compatible vision API (LM Studio, OpenRouter, whatever), or Windows native OCR. Transcripts are cached by engine, model, and image hash so unchanged pages don't get run again.
- Can optionally ask the same model to guess Obsidian tags or pull action items out of transcripts.
- Gives you a local-only web dashboard on `127.0.0.1` to poke through folders, compare scans with transcripts, run OCR per page, and change settings.
- Runs in the background (`daemon` or `auto_sync_interval`), exports notes to PDF/HTML/ZIP, and can ping ntfy, Discord, or Slack when an unattended sync breaks.

## Quick start

If you use [pipx](https://pipx.pypa.io) this is the easiest way:

```bash
pipx install git+https://github.com/desyncc/inkbridge.git
```

That gives you an `inkbridge` command anywhere (just swap `python companion.py` for `inkbridge` below). Update with `pipx upgrade inkbridge`, or pin a version like `pipx install git+https://github.com/desyncc/inkbridge.git@v1.2.0`.

Otherwise, from a normal checkout:

1. **Install it** (Python 3.10+):

   ```bash
   git clone https://github.com/desyncc/inkbridge.git
   cd inkbridge
   python -m venv .venv
   source .venv/bin/activate      # Windows: .venv\Scripts\activate
   pip install -r requirements.txt
   ```

2. **Pick an OCR backend.** The default is [Ollama](https://ollama.com) running locally:

   ```bash
   ollama pull qwen3.5:9b
   ```

   If your machine is smaller, `qwen3.5:4b` works too (`python companion.py set-engine ollama --model qwen3.5:4b`). If you'd rather use Gemini, run `python companion.py set-engine gemini` and drop a [Google AI Studio](https://aistudio.google.com) key into Settings.

3. **Log in to Viwoods:**

   ```bash
   python companion.py login
   ```

   Password input is hidden and never saved. If Viwoods changes their login flow and password login stops working, run `python companion.py login --token` and paste `localStorage.getItem('token')` (or the `Access-Token` header) from `cloud.viwoods.com`.

4. **Start the dashboard and set your vault path:**

   ```bash
   python companion.py serve
   ```

   Open `http://127.0.0.1:8765`, open Settings, and point **Obsidian Vault Path** at your vault (like `/home/you/Obsidian` or `C:/Users/You/Obsidian`). Syncs won't run at all until that points to a folder that actually exists.

5. **Check that everything talks to each other:**

   ```bash
   python companion.py doctor
   python companion.py status
   ```

   `doctor` checks Python, packages, config, login, vault permissions, and your OCR backend. It scrubs tokens, keys, and your home folder, so it's safe to paste into a GitHub issue.

6. **Dry run, then sync for real:**

   ```bash
   python companion.py sync --dry-run
   python companion.py sync
   ```

   First sync transcribes every page once, so if you have a lot of notes go make some food or whatever. After that it only runs on what changed.

## Updating

Your config, Viwoods token, sync state, and OCR cache live outside the repo (in `~/.viwoods/`, or in the `viwoods-data` volume for Docker), so updating won't wipe any of that.

- **pipx:**

  ```bash
  pipx upgrade inkbridge
  ```

  If you originally pinned a tag like `@v1.1.0`, `pipx upgrade` stays on that tag. Run this instead to jump to the new release (or leave off `@v1.2.0` to track `main`):

  ```bash
  pipx install --force git+https://github.com/desyncc/inkbridge.git@v1.2.0
  ```

- **Git checkout:**

  ```bash
  git pull
  source .venv/bin/activate      # Windows: .venv\Scripts\activate
  pip install -r requirements.txt
  ```

- **Docker:**

  ```bash
  git pull
  docker compose up -d --build
  ```

After updating, restart `serve` or `daemon` (or run `systemctl --user restart inkbridge` if you use the systemd unit) so the new code actually loads.

## Daily notes and the Daily app

Daily notes are the part that trips people up the most, so here's what it's actually doing under the hood:

- **How it finds your daily notes:** With `obsidian_daily_notes` on, it checks the **Periodic Notes** plugin (`.obsidian/plugins/periodic-notes/data.json`) first if that's enabled, then Obsidian's core **Daily notes** plugin (`.obsidian/daily-notes.json`, or Obsidian's default vault-root `YYYY-MM-DD` if the plugin is on without a config file). If neither is enabled it falls back to `daily_folder` and checks `<Month>/YYYY-MM-DD.md`, `YYYY-MM-DD.md`, and subfolders under it. It ignores `99 - Viwoods/` and hidden folders like `.trash/`. Month and weekday names are English no matter what language Obsidian is set to.
- **Missing notes are skipped on purpose:** `create_missing_daily_notes` starts out `false` because nobody wants a first sync dumping 30 blank notes into a vault that uses Templater or some custom layout. Flip it to `true` if you want InkBridge to make them for you (it fills in Obsidian template variables like `{{date}}`, `{{title}}`, `{{time}}`, `{{date:FORMAT}}`, `{{yesterday}}`, and `{{tomorrow}}`, and leaves `<% %>` Templater stuff alone).
- **Where it writes inside a note:** It looks for `daily_heading` (default `# Transcribed text from AiPaper:`) and writes between `%% viwoods:start %%` and `%% viwoods:end %%`. Each source gets its own `%% viwoods:note <uuid> %%` block so a couple notebooks can land in the same day without overwriting each other. In Obsidian `%% %%` comments disappear in Reading view and just sit dimmed in the editor. Old `<!-- -->` markers get upgraded in place next time that note syncs.
- **Journal notebooks vs. the Daily app:** A Paper notebook named after a date (like `2026-09-02`) goes to that day. An undated one inside `Journals` stays on the day it was created. The Viwoods **Daily** app is a completely separate cloud API with no folder tree, so it syncs into a `daily-app` block in the same daily note. To-dos show up as flat checkboxes (Viwoods' `level` field is priority, not nesting, even if older versions treated it like indentation), with typed `remark` text and handwritten `remarkUrl` notes indented underneath. It queries through tomorrow to avoid timezone drift and cleans up deleted dates when `remove_deleted_notebooks` is on.
- **Single open to-dos note (opt-in):** Turn on `daily_todo_list` to keep one `To-dos.md` file at the top of `vault_mirror_folder` (default `99 - Viwoods/To-dos.md`) listing every unfinished, undeleted Daily app to-do grouped oldest first by date, with remarks indented underneath. It is overwritten on each full sync and `daily` sync, so check items off on the tablet (your per-day daily notes stay unchanged). Because Viwoods only moves unfinished to-dos forward when you accept a prompt on the tablet, `To-dos.md` checks back 365 days and remembers older open items until they're finished or deleted. It never overwrites a `To-dos.md` InkBridge didn't create, and leaves the note alone if a to-do fetch fails.

## Troubleshooting

**Daily app stuff isn't showing up in Obsidian**
1. Run `python companion.py doctor`. Look at the `Daily notes` line to make sure it picked the folder your vault actually uses, and check if `create missing` is `on` or `off`.
2. Run `python companion.py daily --dry-run`. If dates get skipped because the note doesn't exist yet, either make the notes in Obsidian, point `daily_folder` at the right spot (or turn on Daily notes / Periodic Notes in Obsidian), or set `create_missing_daily_notes` to `true`.
3. Double check that Daily on the tablet actually synced to `cloud.viwoods.com`. Its cloud sync is separate from Paper's.
4. If you're on `v1.1.0` or older, handwritten Daily to-dos were getting skipped. Update to `v1.2.0` or newer.

**Login broke or token expired**
- InkBridge tries to renew tokens before they expire (and once on a rejection). If that fails, run `python companion.py login` again (or `python companion.py login --token` with a token from your browser). If the daemon is running it checks again every 30 minutes, so you don't need to restart it.

**Pages got skipped or say incomplete**
- If Ollama or whatever OCR server you're using is down, InkBridge writes the stuff that worked and doesn't mark that note as synced, so the next run retries it automatically. `python companion.py doctor` will usually tell you what's wrong with the backend or model name.

**Deleted notebooks didn't disappear from the vault**
- If more than `max_deletions_per_sync` notebooks (or more than half of a library of 3+) vanish at once, it assumes something weird happened with the account or cloud API and holds off. Once you verify they're actually gone on the tablet, run `python companion.py sync --confirm-deletions` (or click OK in the dashboard).

## Commands

| Command | What it does |
| --- | --- |
| `python companion.py serve` | Starts the web dashboard at `http://127.0.0.1:8765` (alias: `gui`). Takes `--port` and `--no-browser`. |
| `python companion.py login` | Logs in with email and hidden password prompt (`--email`), or pastes a browser token (`--token`). |
| `python companion.py doctor` | Checks Python, packages, config, login, vault, OCR backend, alerts, and last sync. Exits non-zero if something's broken. |
| `python companion.py status` | Shows connection status, tablet info, cloud counts, detected daily notes layout, and last sync health. |
| `python companion.py set-engine <engine>` | Switches OCR backend (`ollama`, `lmstudio`, `gemini`, `windows`), with optional `--model`, `--url`, `--think`/`--no-think`. |
| `python companion.py sync` | Full sync across all cloud apps plus the Daily app. Supports `--dry-run`, `--force`, `--engine`, and `--confirm-deletions`. |
| `python companion.py journals` | Syncs only the `Journals` folder in Paper (`--days`, `--force`, `--engine`). |
| `python companion.py daily` | Syncs only the Viwoods Daily app (`--days`, `--dry-run`, `--force`, `--engine`). |
| `python companion.py export [query]` | Exports a note by title or UUID to `pdf` (default), standalone `html`, or `zip` (`--list`, `--format`, `--output`/`-o`). |
| `python companion.py daemon` | Runs scheduled syncs in a loop with exponential backoff (`--interval` in minutes, default 30). |
| `python companion.py test-notify` | Sends a test ping to `notify_url`. |

If you want `daemon` running as a systemd user service on Linux, there's a unit file at [`contrib/inkbridge.service`](contrib/inkbridge.service).

The dashboard only binds to `127.0.0.1`, checks `Host` against `localhost`/`127.0.0.1` (stops DNS rebinding), and rejects writes coming from other websites in your browser. Opening a note doesn't run OCR on its own, it only runs when you hit **Transcribe Page**.

## Configuration

All the app data lives outside the repo in `~/.viwoods/` (change it with `VIWOODS_DATA_DIR`):

- `config.json`: settings, Viwoods token, and OCR API keys (`0600` on POSIX)
- `sync_state.json`: what's been synced, timestamps, and fingerprints
- `ocr_cache.json`: cached transcripts keyed by engine, model, and SHA-256
- `cache/`: downloaded page scans and audio clips (`0700` on POSIX)

If you still have old files in the repo root (`.viwoods_config.json` and friends), they get moved into `~/.viwoods/` automatically unless `VIWOODS_DATA_DIR` is set. Don't commit these or put them in a shared folder. On Windows, if you edit `config.json` by hand, use doubled backslashes (`C:\\Users\\You\\Obsidian`) or forward slashes (`C:/Users/You/Obsidian`). If the JSON doesn't parse, InkBridge prints the line and column and leaves the file alone instead of wiping it.

| Key | Default | What it does |
| --- | --- | --- |
| `token` | `""` | Viwoods `Access-Token` (JWT). Required. |
| `api_base_url` | `"https://api.viwoods.com"` | Viwoods Cloud API root. |
| `vault_path` | `"C:\\Users\\You\\Obsidian"` | Full path to your Obsidian vault. |
| `vault_mirror_folder` | `"99 - Viwoods"` | Folder in the vault for mirrored notebooks. |
| `vault_attachments_folder` | `"99 - Viwoods/Attachments"` | Where page PNGs and recordings end up. |
| `daily_folder` | `"10 - Journals"` | Daily notes folder when `obsidian_daily_notes` doesn't find plugin settings. |
| `daily_heading` | `"# Transcribed text from AiPaper:"` | Exact line heading in a daily note where transcripts get injected. |
| `obsidian_daily_notes` | `true` | Read Periodic Notes or core Daily notes settings from `.obsidian/`. Configs from before this existed keep `false`. |
| `create_missing_daily_notes` | `false` | Make missing daily notes instead of skipping them. Configs from before this existed keep `true`. |
| `day_first` | `false` | Read ambiguous dated notebook names (`04-05-2026`) as DD-MM-YYYY instead of MM-DD-YYYY. Something like `13-04-2026` always works either way. |
| `ocr_engine` | `"ollama"` | `ollama`, `lmstudio`, `gemini`, or `windows` (Windows only, meant for printed text so handwriting is kinda rough). |
| `gemini_api_key` | `""` | Google AI Studio API key. |
| `gemini_model` | `"gemini-3.8-flash"` | Gemini model ID. If your config still has the dead `gemini-2.0-flash` default it switches to `gemini-3.8-flash` automatically. |
| `lmstudio_url` | `"http://localhost:1234/v1"` | OpenAI-compatible vision API base URL (LM Studio, OpenRouter, etc.). |
| `lmstudio_model` | `"qwen2.5-vl-7b-instruct"` | Model ID for that endpoint. |
| `lmstudio_api_key` | `""` | Optional bearer token for hosted services like OpenRouter (`https://openrouter.ai/api/v1`). Leave blank for local LM Studio. Setting a key treats it as hosted (skips `gpu_busy_limit` and leaves off `temperature`). |
| `ollama_url` | `"http://localhost:11434"` | Ollama server URL. |
| `ollama_model` | `"qwen3.5:9b"` | Ollama vision model name. |
| `ollama_think` | `false` | Turns on `think` for reasoning models in Ollama. Slower, sometimes reads messy handwriting better. |
| `ollama_keep_alive` | `""` | Ollama `keep_alive` duration (`"30s"`, `"5m"`, `"0"` to unload right away). Blank keeps Ollama's default. |
| `gpu_busy_limit` | `0` | Waits before local model calls when AMD sysfs `gpu_busy_percent` is at or above this number. `0` turns it off. Ignored on other GPUs and for manual dashboard OCR. |
| `infer_tags` | `false` | Asks the model to suggest Obsidian tags for mirrored notebook frontmatter (one extra cached text call per notebook). |
| `max_inferred_tags` | `6` | Cap on how many tags `infer_tags` adds. |
| `infer_tasks` | `false` | Pulls action items into a "Viwoods Tasks" callout under `daily_heading` and in mirrored notes (cached). |
| `max_inferred_tasks` | `10` | Cap on how many tasks `infer_tasks` adds. |
| `auto_sync_interval` | `0` | Minutes between automatic full syncs while `serve` is running. `0` disables it. |
| `download_recordings` | `true` | Saves meeting audio into the attachments folder and links it. |
| `remove_deleted_notebooks` | `true` | Removes mirrored notes, attachments, daily-note copies, and deleted Daily app dates when deleted on the tablet. Moves and renames always happen either way. |
| `max_deletions_per_sync` | `10` | Holds back deletions if more than this many notebooks (or over half of a library of 3+) disappear in one go. `0` turns the check off. |
| `notify_url` | `""` | Secret ntfy topic URL or Discord/Slack webhook for unattended sync alerts. |
| `max_pages_per_notebook` | `50` | Page cap per notebook so a 400-page PDF planner doesn't melt your GPU. `0` means no cap. |
| `daily_app_days_back` | `30` | How many days back to query the Viwoods Daily app. |
| `daily_todo_list` | `false` | Keeps one `To-dos.md` note at the top of `vault_mirror_folder` listing all unfinished, undeleted Daily app to-dos grouped oldest first by date. Overwritten on each full sync and `daily` sync. |

## Alerts

If you run `daemon` or `serve` with `auto_sync_interval`, set `notify_url` so you actually find out if it stops syncing:

```json
"notify_url": "https://ntfy.sh/your-long-unguessable-topic"
```

Discord and Slack webhooks work too. Test it with `python companion.py test-notify`.

Alerts never contain notebook names or note text. You get one ping when something breaks and one when it works again:

- Viwoods login was rejected and couldn't be renewed
- `vault_path` is missing
- Two failed syncs in a row
- Deletions held back by `max_deletions_per_sync`

Manual CLI runs just print to the terminal and don't send notifications.

## Docker

There's a `Dockerfile` and `docker-compose.yml` if you want to stick this on a headless server:

1. Point the vault volume in `docker-compose.yml` at your Obsidian vault:
   ```yaml
   volumes:
     - /path/to/your/obsidian/vault:/vault
   ```
2. Build and run it:
   ```bash
   docker compose up -d --build
   ```
3. The dashboard only binds to loopback by default, so reach it with an SSH tunnel:
   ```bash
   ssh -L 8765:localhost:8765 your-server
   ```
   If you want LAN access instead, change the port mapping to `"8765:8765"` and set `VIWOODS_ALLOWED_HOSTS` (like `"my-server.local,192.168.1.20"`). Only do that on a network you trust because there's no login on the dashboard.
4. Open Settings in the dashboard and set `vault_path` to `/vault` (and `ollama_url` to `http://host.docker.internal:11434` if Ollama runs on the host).

Config, state, and caches live in the `viwoods-data` volume (`VIWOODS_DATA_DIR=/data`). One-off commands go through `docker compose exec`:

```bash
docker compose exec -it viwoods python companion.py login
docker compose exec viwoods python companion.py doctor
docker compose exec viwoods python companion.py export "Morning Pages" --format pdf
```

If you'd rather run the daemon than the dashboard, override `command:` in `docker-compose.yml` or run:

```bash
docker compose run --rm viwoods python companion.py daemon --interval 30
```

## Vault layout

```text
<vault>/
├── 10 - Journals/
│   └── September/
│       └── 2026-09-02.md
│           ├── ## Landing
│           ├── ## Timeline
│           ├── # Transcribed text from AiPaper:
│           │   ├── %% viwoods:start %%
│           │   ├── %% viwoods:note 0d7e25d2... %%
│           │   ├── ![[99 - Viwoods/Attachments/2026-09-02_0d7e25d2_p1.png]]
│           │   ├── transcribed text...
│           │   ├── %% viwoods:note-end 0d7e25d2... %%
│           │   └── %% viwoods:end %%
│           └── ## Check-ins                 (never touched)
│
└── 99 - Viwoods/
    ├── Attachments/
    │   └── 2026-09-02_0d7e25d2_p1.png       (<title>_<uuid8>_p<n>.png)
    ├── Paper/
    │   ├── Journals/
    │   │   ├── 2026-09-01.md
    │   │   └── 2026-09-02.md
    │   └── Ideas.md
    └── Meeting/
        └── TeamSync.md
```

## Privacy and caveats

No analytics or telemetry. Network traffic only goes here:

| Where | Why |
| --- | --- |
| Viwoods Cloud (`api.viwoods.com` and the media URLs it returns) | Pulling your notebooks, Daily entries, and page scans (same service the tablet uses). |
| Your OCR backend | Ollama and LM Studio stay on your machine (or wherever you point the URL). Gemini and hosted OpenAI-compatible APIs (when `lmstudio_api_key` is set) get your page images for transcription. Windows OCR is offline. |
| `notify_url` (optional) | Failure/recovery alerts with causes and counts only, never note contents. |

See [SECURITY.md](SECURITY.md) for how secrets and dashboard access checks work.

Stuff worth knowing upfront:
- It uses Viwoods' unofficial cloud API, so an update on their end can break it with zero warning.
- Sync is one-way (tablet to vault). Don't edit files inside `99 - Viwoods/` because updates overwrite them.
- Handwriting accuracy depends completely on your model. Check anything important.
- One Viwoods account per install.

## Tests and contributing

```bash
pip install -e ".[dev]"
python -m pytest
```

Tests run against a temp `VIWOODS_DATA_DIR` and a fake Viwoods API, so they never touch your real config or vault. CI runs pytest, `ruff`, and a clean install check on Linux (Python 3.10 and 3.14) and Windows.

Issues, fixes, and ideas are welcome. Check [CONTRIBUTING.md](CONTRIBUTING.md) (include `doctor` output for bugs), [CHANGELOG.md](CHANGELOG.md), and [LICENSE](LICENSE).
