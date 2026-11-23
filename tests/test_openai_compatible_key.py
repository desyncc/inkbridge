"""
The OpenAI-compatible engine (`lmstudio`) can also talk to a hosted service such as OpenRouter.
It sends `lmstudio_api_key` as a bearer token, and a key marks the endpoint as hosted: it
doesn't wait for the local GPU, and doesn't send a sampling setting that hosted models may reject.
"""

import json

import httpx
import pytest
from fastapi.testclient import TestClient

import viwoods.config as config_module
import viwoods.gpuguard as gpuguard
from viwoods import ocr as ocr_module
from viwoods import server
from viwoods.config import Config
from viwoods.ocr import OCREngine, OCRError

KEY = "sk-or-v1-SECRET-KEY-VALUE"
OPENROUTER = "https://openrouter.ai/api/v1"
HAIKU = "anthropic/claude-haiku-5.5"


@pytest.fixture
def image(tmp_path):
    path = tmp_path / "page.png"
    path.write_bytes(str(tmp_path).encode())  # distinct bytes per test, so the OCR cache never has it
    return str(path)


@pytest.fixture
def ocr(config):
    config.ocr_engine = "lmstudio"
    config.lmstudio_url = OPENROUTER
    config.lmstudio_model = HAIKU
    return OCREngine(config)


@pytest.fixture
def requests_seen(monkeypatch):
    """Answers every OpenAI-style call with a transcript and records the requests."""
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": "hello world"}}]})

    real_client = httpx.Client
    monkeypatch.setattr(
        ocr_module.httpx, "Client",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs))
    return seen


def body_of(request):
    return json.loads(request.content)


# --- the key ------------------------------------------------------------------

def test_the_key_is_sent_as_a_bearer_token_when_transcribing(ocr, image, requests_seen):
    ocr.config.lmstudio_api_key = KEY

    assert ocr.transcribe(image) == "hello world"

    request = requests_seen[0]
    assert request.headers["authorization"] == f"Bearer {KEY}"
    assert str(request.url) == f"{OPENROUTER}/chat/completions"
    assert body_of(request)["model"] == HAIKU
    assert KEY not in str(request.url)


def test_the_key_is_sent_for_tag_and_task_calls_too(ocr, requests_seen):
    ocr.config.lmstudio_api_key = KEY

    assert ocr._chat_lmstudio("suggest tags") == "hello world"

    assert requests_seen[0].headers["authorization"] == f"Bearer {KEY}"


def test_a_rejected_key_is_an_error_that_does_not_repeat_the_key(ocr, image, monkeypatch):
    ocr.config.lmstudio_api_key = KEY
    real_client = httpx.Client
    monkeypatch.setattr(
        ocr_module.httpx, "Client",
        lambda **kwargs: real_client(
            transport=httpx.MockTransport(lambda request: httpx.Response(401, json={"error": "no"})),
            **kwargs))

    with pytest.raises(OCRError) as excinfo:
        ocr.transcribe(image)

    assert KEY not in str(excinfo.value)
    assert ocr.cached_transcript(image) is None


# --- a local server keeps working exactly as before ------------------------------

def test_without_a_key_nothing_is_sent_that_a_local_server_did_not_get_before(ocr, image, requests_seen):
    ocr.config.lmstudio_url = "http://localhost:1234/v1"
    ocr.config.lmstudio_api_key = ""

    ocr.transcribe(image)

    request = requests_seen[0]
    assert "authorization" not in request.headers
    assert body_of(request)["temperature"] == 0.2


# --- a key means a hosted service ------------------------------------------------

def test_a_hosted_endpoint_is_not_sent_a_temperature(ocr, image, requests_seen):
    ocr.config.lmstudio_api_key = KEY

    ocr.transcribe(image)
    ocr._chat_lmstudio("suggest tags")

    assert all("temperature" not in body_of(r) for r in requests_seen)


@pytest.fixture
def gpu_waits(monkeypatch):
    waits = []
    monkeypatch.setattr(gpuguard, "wait_until_quiet", lambda limit: waits.append(limit))
    return waits


def test_a_local_endpoint_still_waits_for_a_quiet_gpu(ocr, image, requests_seen, gpu_waits):
    ocr.config.lmstudio_url = "http://localhost:1234/v1"
    ocr.config.gpu_busy_limit = 50
    ocr.hold_for_gpu = True

    ocr.transcribe(image)

    assert gpu_waits == [50]


def test_a_hosted_endpoint_does_not_wait_for_the_gpu(ocr, image, requests_seen, gpu_waits):
    ocr.config.lmstudio_api_key = KEY
    ocr.config.gpu_busy_limit = 50
    ocr.hold_for_gpu = True

    ocr.transcribe(image)
    ocr._chat_lmstudio("suggest tags")

    assert gpu_waits == [], "a call to a hosted service doesn't use this machine's GPU"


# --- the dashboard -----------------------------------------------------------------

@pytest.fixture
def dashboard(tmp_path, monkeypatch):
    monkeypatch.setattr(config_module, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.delenv(server.ALLOWED_HOSTS_ENV, raising=False)
    config_module.save_config(Config(token="t", lmstudio_api_key=KEY))
    return TestClient(server.app, base_url="http://127.0.0.1:8765")


def test_the_api_key_is_never_sent_back_to_the_dashboard(dashboard):
    body = dashboard.get("/api/config").json()["config"]

    assert "lmstudio_api_key" not in body
    assert body["has_lmstudio_api_key"] is True
    assert KEY not in json.dumps(body)
    assert KEY not in json.dumps(dashboard.get("/api/status").json())


def test_the_api_key_can_be_saved_from_the_dashboard(dashboard):
    response = dashboard.post("/api/config", json={"lmstudio_api_key": "sk-or-NEW", "lmstudio_url": OPENROUTER},
                              headers={"Origin": "http://127.0.0.1:8765"})

    assert response.status_code == 200
    saved = config_module.load_config()
    assert saved.lmstudio_api_key == "sk-or-NEW"
    assert saved.lmstudio_url == OPENROUTER
