"""The real service (its database, its queue, its files in a temporary folder), with a small stand-in for Ollama: an
HTTP server whose embeddings bring together texts that share words, and whose decisions the test writes."""
import hashlib
import importlib
import json
import math
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient


def embedding(text: str) -> list[float]:
    v = [0.0] * 256
    for word in re.findall(r"\w+", text.lower()):
        v[int(hashlib.md5(word.encode()).hexdigest(), 16) % 256] += 1.0
    norm = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / norm for x in v]


class Ollama:
    def __init__(self):
        self.prompts: list[str] = []                 # what the triage model was asked
        self.embedded: list[str] = []
        self.decisions: list = []                    # its next answers: a dict, or an HTTP status to fail with
        self.down = False                            # embeddings fail
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                status, out = 200, {}
                if self.path == "/api/generate":
                    fake.prompts.append(body["prompt"])
                    decision = fake.decisions.pop(0) if fake.decisions else {"store": False, "summary": "", "reason": "nothing"}
                    if isinstance(decision, int):
                        status = decision
                    else:
                        out = {"response": json.dumps(decision)}
                elif fake.down:
                    status = 500
                elif self.path == "/api/embeddings":
                    fake.embedded.append(body["prompt"])
                    out = {"embedding": embedding(body["prompt"])}
                elif self.path == "/api/embed":
                    fake.embedded += body["input"]
                    out = {"embeddings": [embedding(t) for t in body["input"]]}
                data = json.dumps(out).encode()
                self.send_response(status)
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def ollama():
    fake = Ollama()
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


TOKEN = "test-token-of-the-memory-service"


@pytest.fixture
def service(tmp_path, monkeypatch, ollama):
    """The module app.py, read again with this test's settings."""
    for name in ("AIRANIS_LANG", "AIRANIS_TEXTS_DIRS", "MEMORY_RESTRICTED_EXEMPT", "EMBED_MODEL", "FILTER_MODEL",
                 "SEARCH_MAX_RESULTS", "SEARCH_MAX_DISTANCE", "QUEUE_PATH", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AIRANIS_MEMORY_TOKEN", TOKEN)
    monkeypatch.setenv("OLLAMA_URL", ollama.url)
    monkeypatch.setenv("CHROMA_PATH", str(tmp_path / "chroma"))
    monkeypatch.setenv("FILES_PATH", str(tmp_path / "files"))
    monkeypatch.setenv("MAX_DOCUMENT_BYTES", "1000")
    sys.modules.pop("app", None)
    yield importlib.import_module("app")
    sys.modules.pop("app", None)


@pytest.fixture
def api(service):
    with TestClient(service.app, headers={"Authorization": f"Bearer {TOKEN}"}) as client:
        yield client


@pytest.fixture
def decided(api):
    """Sends a message to /consider and waits for the decision."""
    def run(name: str, text: str, **more) -> dict:
        job = api.post(f"/memories/{name}/consider", json={"text": text, **more}).json()["job_id"]
        for _ in range(200):
            state = api.get(f"/memories/{name}/jobs/{job}").json()
            if state["status"] == "done":
                return state["decision"]
            time.sleep(0.05)
        raise AssertionError(f"no decision: {state}")
    return run
