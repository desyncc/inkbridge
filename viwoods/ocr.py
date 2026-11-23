import base64
import hashlib
import os
import re
import subprocess
import sys
from typing import List, Optional
import httpx

from .config import Config
from .jsonstore import read_json, update_json
from .paths import data_path

CACHE_FILE = data_path("ocr_cache.json")
TAG_CACHE_FILE = data_path("tag_cache.json")
TASK_CACHE_FILE = data_path("task_cache.json")

# Transcripts held in memory before the cache file is rewritten. A notebook is
# flushed as soon as it finishes, so at most this many can be lost on a crash.
CACHE_FLUSH_EVERY = 10


class OCRError(RuntimeError):
    """A page could not be transcribed (as opposed to being blank)."""


class OCRConfigurationError(OCRError):
    """The selected OCR engine cannot run as configured on this machine."""


class OCREngine:
    def __init__(self, config: Config):
        self.config = config
        self.cache = self._load_cache()
        # Keys transcribed by this process, merged into the file on each save.
        self._pending: set = set()
        self._warned: set = set()
        self.tag_cache = read_json(TAG_CACHE_FILE, {})
        self.task_cache = read_json(TASK_CACHE_FILE, {})
        # Set by bulk syncs (the daemon, the dashboard's sync): wait for a quiet GPU before each
        # local-model call. Left False for a page the user asked to transcribe by hand.
        self.hold_for_gpu = False

    def _gpu_gate(self) -> None:
        limit = int(getattr(self.config, "gpu_busy_limit", 0) or 0)
        if self.hold_for_gpu and limit > 0:
            from .gpuguard import wait_until_quiet
            wait_until_quiet(limit)

    def _keep_alive(self, payload: dict) -> dict:
        keep = getattr(self.config, "ollama_keep_alive", "") or ""
        if keep:
            payload["keep_alive"] = keep
        return payload

    def _warn_once(self, key: str, message: str) -> None:
        """Prints a configuration error once per process, not once per page."""
        if key not in self._warned:
            self._warned.add(key)
            print(f"Error: {message}")

    def _active_model(self, engine: str) -> str:
        """The model identifying this engine's output, for cache keying."""
        return {
            "ollama": self.config.ollama_model,
            "lmstudio": self.config.lmstudio_model,
            "gemini": self.config.gemini_model,
        }.get(engine, "native") or "default"

    def _load_cache(self) -> dict:
        return read_json(CACHE_FILE, {})

    def flush_cache(self) -> None:
        """Writes any transcripts still held in memory. Call at a safe point."""
        self._save_cache(force=True)

    def _save_cache(self, force: bool = False):
        """
        Merges the transcripts produced by this process into the file on disk,
        so a parallel sync's results are not thrown away.

        Writes are batched: the cache file holds every transcript ever made,
        so rewriting it after each page turns a long sync into O(pages²) of
        JSON serialization.
        """
        if not force and len(self._pending) < CACHE_FLUSH_EVERY:
            return

        pending = {key: self.cache[key] for key in self._pending if key in self.cache}
        if not pending:
            return

        def mutate(disk_cache: dict) -> None:
            disk_cache.update(pending)

        try:
            self.cache = update_json(CACHE_FILE, mutate, {})
            self._pending.clear()
        except Exception as e:
            print(f"Warning: Failed to save OCR cache: {e}")

    def get_image_hash(self, image_path: str) -> str:
        h = hashlib.sha256()
        with open(image_path, "rb") as f:
            while chunk := f.read(8192):
                h.update(chunk)
        return h.hexdigest()

    def cache_key(self, image_path: str) -> str:
        """
        Cache key for this image under the *current* engine and model, so
        switching models does not serve a transcript produced by the old one.
        """
        engine = (self.config.ocr_engine or "").lower()
        return f"{engine}:{self._active_model(engine)}:{self.get_image_hash(image_path)}"

    def cached_transcript(self, image_path: str) -> Optional[str]:
        """Returns the cached transcript ("" is a real result), or None if absent."""
        if not os.path.exists(image_path):
            return None
        return self.cache.get(self.cache_key(image_path))

    def transcribe(self, image_path: str, context_prompt: str = "", force: bool = False) -> str:
        """
        Transcribes a handwritten notebook page image to Markdown text.

        Returns "" for a genuinely blank page. Raises OCRError when the page
        could not be transcribed (engine down, misconfigured, request failed),
        so callers never mistake a failure for a blank page and record it as
        done.
        """
        if not os.path.exists(image_path):
            return ""

        engine = (self.config.ocr_engine or "").lower()
        key = self.cache_key(image_path)

        # A blank page transcribes to "" — a real result worth caching, so it
        # is not re-OCR'd on every sync. --force bypasses the cache entirely.
        if not force and key in self.cache:
            return self.cache[key] or ""

        try:
            if engine == "gemini":
                if not (self.config.gemini_api_key or "").strip():
                    raise OCRConfigurationError(
                        "Gemini selected but no API key configured. Add one in "
                        "Settings, or switch the OCR engine (e.g. ollama)."
                    )
                result = self._transcribe_gemini(image_path, context_prompt)
            elif engine == "ollama":
                result = self._transcribe_ollama(image_path, context_prompt)
            elif engine == "lmstudio":
                result = self._transcribe_lmstudio(image_path, context_prompt)
            elif engine == "windows":
                if sys.platform != "win32":
                    raise OCRConfigurationError(
                        f"OCR engine 'windows' only runs on Windows (this is "
                        f"{sys.platform}). Switch to 'ollama', 'lmstudio' or "
                        f"'gemini' — no pages will be transcribed until you do."
                    )
                result = self._transcribe_windows(image_path)
            else:
                raise OCRConfigurationError(
                    f"Unknown OCR engine '{engine}'. Valid engines: ollama, "
                    f"lmstudio, gemini, windows."
                )
        except OCRConfigurationError as e:
            # Same message for every page, so print it once per process.
            self._warn_once(str(e), str(e))
            raise
        except Exception as e:
            # No quiet switch to another engine (Windows OCR used to stand in
            # on Windows): its text would be cached as this engine's and the
            # note marked done, so the chosen engine would never be retried.
            print(f"Error: OCR engine '{engine}' failed ({e}). Ensure Ollama or your vision service is running.")
            raise OCRError(f"OCR engine '{engine}' failed ({e})") from e

        self.cache[key] = result
        self._pending.add(key)
        self._save_cache()

        return result

    def tag_cache_key(self, text: str) -> str:
        """Cache key for a tag suggestion, scoped to the current engine and model."""
        engine = (self.config.ocr_engine or "").lower()
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        return f"{engine}:{self._active_model(engine)}:{digest}"

    @staticmethod
    def _sanitize_tag(raw: str) -> str:
        """Obsidian tags: no spaces or leading '#', so normalize to kebab-case."""
        tag = raw.strip().lstrip("#").strip().lower()
        tag = re.sub(r"[\s_]+", "-", tag)
        tag = re.sub(r"[^a-z0-9/\-]", "", tag)
        return tag.strip("-/")

    def _parse_tags(self, raw: str, max_tags: int) -> List[str]:
        """Turns a model's comma/newline-separated reply into clean, deduped tags."""
        raw = re.sub(r"<think>.*?</think>", "", raw or "", flags=re.DOTALL)
        candidates = re.split(r"[,\n]+", raw)
        tags: List[str] = []
        seen = set()
        for candidate in candidates:
            tag = self._sanitize_tag(candidate)
            if tag and tag not in seen:
                seen.add(tag)
                tags.append(tag)
            if len(tags) >= max_tags:
                break
        return tags

    def infer_tags(self, text: str, force: bool = False) -> List[str]:
        """
        Asks the active engine's model to suggest Obsidian tags for a
        notebook's combined transcript. Results are cached per engine, model
        and text content, like transcripts are.
        """
        text = (text or "").strip()
        if not text:
            return []

        engine = (self.config.ocr_engine or "").lower()
        key = self.tag_cache_key(text)
        if not force and key in self.tag_cache:
            return self.tag_cache[key]

        max_tags = max(1, getattr(self.config, "max_inferred_tags", 6))
        prompt = (
            f"Suggest up to {max_tags} short topical tags for organizing the note below in "
            "Obsidian. Base them only on concrete topics, projects, people or themes actually "
            "present in the text. Rules: lowercase, hyphens instead of spaces, no punctuation, "
            "no leading '#', no generic words like 'note', 'journal' or 'notebook'. "
            "Reply with ONLY the tags, comma-separated, nothing else.\n\n---\n" + text[:6000]
        )

        try:
            if engine == "ollama":
                raw = self._chat_ollama(prompt)
            elif engine == "lmstudio":
                raw = self._chat_lmstudio(prompt)
            elif engine == "gemini":
                if not (self.config.gemini_api_key or "").strip():
                    return []
                raw = self._chat_gemini(prompt)
            else:
                return []
        except Exception as e:
            print(f"Warning: Tag inference failed ({e}).")
            return []

        tags = [f"self/{tag}" for tag in self._parse_tags(raw, max_tags)]

        def mutate(disk_cache: dict) -> None:
            disk_cache[key] = tags

        try:
            self.tag_cache = update_json(TAG_CACHE_FILE, mutate, {})
        except Exception as e:
            print(f"Warning: Failed to save tag cache: {e}")

        return tags

    def task_cache_key(self, text: str) -> str:
        """Cache key for a task suggestion, scoped to the current engine and model."""
        engine = (self.config.ocr_engine or "").lower()
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        return f"{engine}:{self._active_model(engine)}:{digest}"

    def _parse_tasks(self, raw: str, max_tasks: int) -> List[str]:
        """Turns a model's newline-separated reply into clean, deduped task lines."""
        raw = re.sub(r"<think>.*?</think>", "", raw or "", flags=re.DOTALL)
        tasks: List[str] = []
        seen = set()
        for line in raw.splitlines():
            line = line.strip().lstrip("-*").strip()
            line = re.sub(r"^\[[ xX]?\]\s*", "", line)  # strip any checkbox the model added itself
            if not line or line.upper() == "NONE":
                continue
            if line not in seen:
                seen.add(line)
                tasks.append(line)
            if len(tasks) >= max_tasks:
                break
        return tasks

    def infer_tasks(self, text: str, force: bool = False) -> List[str]:
        """
        Asks the active engine's model to pull action items out of a
        notebook's combined transcript. Results are cached per engine, model
        and text content, like transcripts and tags are.
        """
        text = (text or "").strip()
        if not text:
            return []

        engine = (self.config.ocr_engine or "").lower()
        key = self.task_cache_key(text)
        if not force and key in self.task_cache:
            return self.task_cache[key]

        max_tasks = max(1, getattr(self.config, "max_inferred_tasks", 10))
        prompt = (
            f"Read the note below and list up to {max_tasks} concrete action items, tasks or "
            "to-dos the person wrote or clearly implied (e.g. 'need to call the dentist', "
            "'follow up with Sam about the invoice'). Only include real, actionable items — skip "
            "things already marked done, vague statements, and anything not actionable. "
            "Reply with ONLY the tasks, one per line, no numbering or bullets, nothing else. "
            "If there are no tasks, reply with NONE.\n\n---\n" + text[:6000]
        )

        try:
            if engine == "ollama":
                raw = self._chat_ollama(prompt)
            elif engine == "lmstudio":
                raw = self._chat_lmstudio(prompt)
            elif engine == "gemini":
                if not (self.config.gemini_api_key or "").strip():
                    return []
                raw = self._chat_gemini(prompt)
            else:
                return []
        except Exception as e:
            print(f"Warning: Task inference failed ({e}).")
            return []

        tasks = self._parse_tasks(raw, max_tasks)

        def mutate(disk_cache: dict) -> None:
            disk_cache[key] = tasks

        try:
            self.task_cache = update_json(TASK_CACHE_FILE, mutate, {})
        except Exception as e:
            print(f"Warning: Failed to save task cache: {e}")

        return tasks

    def _ollama_options(self, **overrides) -> dict:
        """
        Ollama loads models with a 4096-token context by default. Thinking
        models can burn through that on reasoning alone (observed ~3.5k
        tokens just to decide a page was blank), leaving nothing left for
        the actual answer, which comes back truncated and empty. Give
        thinking room to finish before the response is cut off.
        """
        options = dict(overrides)
        if getattr(self.config, "ollama_think", False):
            options["num_ctx"] = 32768
        return options

    def _chat_ollama(self, prompt: str) -> str:
        """Text-only Ollama chat call, used for tag inference."""
        self._gpu_gate()
        url = f"{self.config.ollama_url.rstrip('/')}/api/chat"
        payload = {
            "model": self.config.ollama_model,
            "messages": [{"role": "user", "content": prompt}],
            "stream": False,
            "think": getattr(self.config, "ollama_think", False),
            "options": self._ollama_options(temperature=0.2)
        }
        self._keep_alive(payload)
        timeout = 600.0 if getattr(self.config, "ollama_think", False) else 120.0
        with httpx.Client(timeout=timeout) as client:
            resp = client.post(url, json=payload)
            resp.raise_for_status()
            data = resp.json()
            return data.get("message", {}).get("content", "").strip()

    def _is_hosted(self) -> bool:
        """
        An API key means the OpenAI-compatible endpoint is a hosted service (OpenRouter, say),
        not a model server on this machine: it doesn't use this GPU, and hosted models may
        reject sampling settings the local ones accept.
        """
        return bool((self.config.lmstudio_api_key or "").strip())

    def _openai_headers(self) -> dict:
        key = (self.config.lmstudio_api_key or "").strip()
        return {"Authorization": f"Bearer {key}"} if key else {}

    def _openai_payload(self, model: str, messages: list) -> dict:
        payload = {"model": model, "messages": messages}
        if not self._is_hosted():
            payload["temperature"] = 0.2
        return payload

    def _chat_lmstudio(self, prompt: str) -> str:
        """Text-only OpenAI-compatible chat call, used for tag inference."""
        if not self._is_hosted():
            self._gpu_gate()
        url = f"{self.config.lmstudio_url.rstrip('/')}/chat/completions"
        payload = self._openai_payload(
            self.config.lmstudio_model, [{"role": "user", "content": prompt}])
        with httpx.Client(timeout=60.0) as client:
            resp = client.post(url, json=payload, headers=self._openai_headers())
            resp.raise_for_status()
            data = resp.json()
            choices = data.get("choices", [])
            if choices:
                return choices[0].get("message", {}).get("content", "").strip()
        return ""

    def _gemini_url(self) -> str:
        return (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self.config.gemini_model}:generateContent"
        )

    def _gemini_headers(self) -> dict:
        # The key goes in a header, not a ?key= query parameter: httpx puts
        # the full URL in its error messages, which end up in logs and in the
        # dashboard.
        return {"x-goog-api-key": (self.config.gemini_api_key or "").strip()}

    def _chat_gemini(self, prompt: str) -> str:
        """Text-only Gemini call, used for tag inference."""
        payload = {"contents": [{"parts": [{"text": prompt}]}]}
        with httpx.Client(timeout=60.0) as client:
            resp = client.post(self._gemini_url(), json=payload, headers=self._gemini_headers())
            resp.raise_for_status()
            data = resp.json()
            candidates = data.get("candidates", [])
            if candidates:
                parts = candidates[0].get("content", {}).get("parts", [])
                return "".join(p.get("text", "") for p in parts).strip()
        return ""

    def _transcribe_windows(self, image_path: str) -> str:
        """Invokes Windows built-in WinRT OCR engine via PowerShell."""
        abs_path = os.path.abspath(image_path).replace("'", "''")
        ps_script = f"""
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | ? {{ $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' }})[0]

function Await($WinRtTask, $ResultType) {{
    $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    $netTask.Result
}}

[Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics, ContentType = WindowsRuntime] | Out-Null
[Windows.Media.Ocr.OcrEngine, Windows.Media, ContentType = WindowsRuntime] | Out-Null

$file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync('{abs_path}')) ([Windows.Storage.StorageFile])
$stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
$decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])

$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if ($engine -eq $null) {{
    [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
    Write-Output ""
}} else {{
    $ocrResult = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
    [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
    Write-Output $ocrResult.Text
}}
"""
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace"
        )
        if proc.returncode != 0:
            # Otherwise a failed run reads as a blank page and gets cached.
            detail = (proc.stderr or proc.stdout).strip().splitlines()
            raise RuntimeError(
                f"PowerShell OCR exited with code {proc.returncode}"
                + (f": {detail[-1][:300]}" if detail else "")
            )
        return proc.stdout.strip()

    def _transcribe_gemini(self, image_path: str, context: str = "") -> str:
        """Transcribes image using Google Gemini Vision API."""
        with open(image_path, "rb") as f:
            img_b64 = base64.b64encode(f.read()).decode("utf-8")

        prompt = (
            "Transcribe this handwritten page from a digital e-ink notebook accurately into clean Markdown. "
            "Preserve bullet points, checkboxes, timestamps, math formulas, headers, and paragraph structure. "
            "Do not add commentary, conversational filler, or introductions—output ONLY the transcribed text."
        )
        if context:
            prompt += f"\nContext regarding this note: {context}"

        payload = {
            "contents": [{
                "parts": [
                    {"text": prompt},
                    {
                        "inline_data": {
                            "mime_type": "image/png",
                            "data": img_b64
                        }
                    }
                ]
            }]
        }

        with httpx.Client(timeout=60.0) as client:
            resp = client.post(self._gemini_url(), json=payload, headers=self._gemini_headers())
            resp.raise_for_status()
            data = resp.json()
            candidates = data.get("candidates", [])
            if candidates:
                parts = candidates[0].get("content", {}).get("parts", [])
                return "".join(p.get("text", "") for p in parts).strip()
        return ""

    def _transcribe_lmstudio(self, image_path: str, context: str = "") -> str:
        """Transcribes image using LM Studio or another OpenAI-compatible Vision API."""
        if not self._is_hosted():
            self._gpu_gate()
        with open(image_path, "rb") as f:
            img_b64 = base64.b64encode(f.read()).decode("utf-8")

        prompt = (
            "Transcribe this handwritten notebook page accurately into clean Markdown. "
            "Preserve formatting, lists, headings, and timestamps. Output only the transcript."
        )

        url = f"{self.config.lmstudio_url.rstrip('/')}/chat/completions"
        payload = self._openai_payload(self.config.lmstudio_model, [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{img_b64}"}}
                ]
            }
        ])

        with httpx.Client(timeout=60.0) as client:
            resp = client.post(url, json=payload, headers=self._openai_headers())
            resp.raise_for_status()
            data = resp.json()
            choices = data.get("choices", [])
            if choices:
                return choices[0].get("message", {}).get("content", "").strip()
        return ""

    def _transcribe_ollama(self, image_path: str, context: str = "") -> str:
        """Transcribes image using local Ollama Vision API (e.g. qwen3.5:9b)."""
        self._gpu_gate()
        try:
            from PIL import Image
            import io
            im = Image.open(image_path)
            # Composite transparent background onto white to avoid solid black background
            if im.mode in ('RGBA', 'LA') or (im.mode == 'P' and 'transparency' in im.info):
                im = im.convert('RGBA')
                bg = Image.new('RGB', im.size, (255, 255, 255))
                bg.paste(im, mask=im.split()[3])
                im = bg
            else:
                im = im.convert('RGB')

            if max(im.size) > 1600:
                im.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=92)
            img_b64 = base64.b64encode(buf.getvalue()).decode("utf-8")
        except Exception:
            with open(image_path, "rb") as f:
                img_b64 = base64.b64encode(f.read()).decode("utf-8")

        prompt = (
            "Transcribe this handwritten page from a digital e-ink notebook accurately into clean Markdown. "
            "Preserve lists, bullet points, checkboxes, headings, dates, math formulas, and paragraph structure. "
            "Render checkboxes as '- [ ]' for unchecked and '- [x]' for checked. "
            "Only transcribe text that is actually visible on the page—do not invent, guess, or fill in illegible "
            "handwriting. If the page is blank or has no legible writing, output nothing. "
            "Do not add commentary, conversational filler, or introductions, and do not wrap the output in a code "
            "block or markdown fence—output ONLY the transcribed text."
        )
        if context:
            prompt += f"\nContext regarding this note: {context}"

        url = f"{self.config.ollama_url.rstrip('/')}/api/chat"
        payload = {
            "model": self.config.ollama_model,
            "messages": [
                {
                    "role": "user",
                    "content": prompt,
                    "images": [img_b64]
                }
            ],
            "stream": False,
            "think": getattr(self.config, "ollama_think", False),
            "options": self._ollama_options(temperature=0.1)
        }
        self._keep_alive(payload)

        # Thinking models can take several minutes to reason through a page
        # before answering; the non-thinking timeout would cut them off.
        timeout = 600.0 if getattr(self.config, "ollama_think", False) else 180.0
        with httpx.Client(timeout=timeout) as client:
            resp = client.post(url, json=payload)
            resp.raise_for_status()
            data = resp.json()
            raw_content = data.get("message", {}).get("content", "").strip()
            # Strip any thinking tags if present
            cleaned = re.sub(r"<think>.*?</think>", "", raw_content, flags=re.DOTALL).strip()
            return cleaned
