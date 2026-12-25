"""The service token, and the refusal to start open to the network."""
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

APP = Path(__file__).parent.parent / "app.py"


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}, {"Authorization": "Bearer "},
                                     {"Authorization": "Basic test-token-of-the-memory-service"},
                                     {"Authorization": "Bearer \u00e9".encode()}])
def test_nothing_without_the_token(service, headers):
    with TestClient(service.app, headers=headers) as client:
        assert client.get("/health").status_code == 200
        for method, path in (("GET", "/memories"), ("DELETE", "/memories?confirm=EFFACER-TOUTES-LES-MEMOIRES"),
                             ("GET", "/memories/notes/items"), ("POST", "/memories/notes/store"),
                             ("POST", "/admin/renommer?ancien=abc&nouveau=abd"), ("GET", "/docs"), ("GET", "/openapi.json"),
                             ("GET", "/health/"), ("GET", "/unknown")):
            assert client.request(method, path, follow_redirects=False).status_code == 401, path


def test_the_token_opens(api):
    assert api.get("/memories").status_code == 200


def test_no_start_without_a_token(service, monkeypatch):
    monkeypatch.setattr(service, "TOKEN", "")
    with pytest.raises(RuntimeError, match="AIRANIS_MEMORY_TOKEN"):
        with TestClient(service.app):
            pass


@pytest.mark.parametrize("host,local", [("127.0.0.1", True), ("127.0.0.2", True), ("::1", True), ("localhost", True),
                                        ("0.0.0.0", False), ("::", False), ("", False), ("192.168.1.2", False),
                                        ("memory.example.org", False)])
def test_only_this_machine_unless_allowed(service, host, local):
    assert bool(service.host_problem(host, False)) is not local
    assert service.host_problem(host, True) == ""


@pytest.mark.parametrize("env,said", [({}, "AIRANIS_MEMORY_TOKEN"), ({"AIRANIS_MEMORY_TOKEN": "short"}, "AIRANIS_MEMORY_TOKEN"),
                                      ({"AIRANIS_MEMORY_TOKEN": "x" * 32, "BIND_HOST": "0.0.0.0"}, "AIRANIS_MEMORY_ALLOW_REMOTE")])
def test_the_command_refuses(tmp_path, env, said):
    base = {k: v for k, v in os.environ.items() if k not in ("AIRANIS_MEMORY_TOKEN", "BIND_HOST", "AIRANIS_MEMORY_ALLOW_REMOTE")}
    base |= {"CHROMA_PATH": str(tmp_path / "chroma"), "FILES_PATH": str(tmp_path / "files"), "PORT": "0"}
    r = subprocess.run([sys.executable, "-B", str(APP)], env=base | env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 1 and said in r.stderr
