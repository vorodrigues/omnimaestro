"""Omnigent detection/auto-start, exercised through the real `omnimaestro` process and a fake `omni`."""

import json
import signal
import subprocess
import sys
import urllib.request
from pathlib import Path

import pytest

from omnimaestro.agents import AGENT_NAMES
from omnimaestro.omnigent import OmnigentError, ensure_omnigent
from conftest import FAKE_OMNIGENT, free_port, http_ok, is_alive, wait_for

OMNIMAESTRO = str(Path(sys.executable).parent / "omnimaestro")


def run_omnimaestro(root, omnigent_url, tmp_path, ui_port=None):
    ui_port = ui_port or free_port()
    log = open(tmp_path / "omnimaestro.log", "w")
    proc = subprocess.Popen(
        [OMNIMAESTRO, "--root", str(root), "--omnigent-url", omnigent_url, "--port", str(ui_port)],
        stdout=log, stderr=subprocess.STDOUT,
    )
    ui = f"http://127.0.0.1:{ui_port}/"
    assert wait_for(lambda: http_ok(ui) or proc.poll() is not None), "UI did not come up"
    assert proc.poll() is None, (tmp_path / "omnimaestro.log").read_text()
    return proc, ui


def calls(fake_omni) -> list[str]:
    path = fake_omni.state / "calls.log"
    return path.read_text().splitlines() if path.exists() else []


def test_reachable_omnigent_is_reused_and_nothing_is_started(root, fake_omni, tmp_path):
    server = subprocess.Popen([sys.executable, str(FAKE_OMNIGENT), str(fake_omni.port)])
    try:
        assert wait_for(lambda: http_ok(f"{fake_omni.url}/health"))
        proc, ui = run_omnimaestro(root, fake_omni.url, tmp_path)
        proc.send_signal(signal.SIGINT)
        assert proc.wait(timeout=15) == 0
        assert calls(fake_omni) == []
        assert server.poll() is None, "the pre-existing Omnigent must keep running"
        assert f"Using the Omnigent server at {fake_omni.url}" in (tmp_path / "omnimaestro.log").read_text()
    finally:
        server.terminate()
        server.wait()


@pytest.mark.parametrize("stop_signal", [signal.SIGINT, signal.SIGTERM], ids=["SIGINT", "SIGTERM"])
def test_absent_omnigent_is_started_and_stopped_on_exit(root, fake_omni, tmp_path, stop_signal):
    assert not http_ok(f"{fake_omni.url}/health")
    proc, ui = run_omnimaestro(root, fake_omni.url, tmp_path)

    assert calls(fake_omni) == ["start --no-open --non-interactive"]
    server_pid = int((fake_omni.state / "server.pid").read_text())
    assert is_alive(server_pid)
    assert http_ok(f"{fake_omni.url}/health")

    proc.send_signal(stop_signal)
    assert proc.wait(timeout=15) == 0
    assert calls(fake_omni) == ["start --no-open --non-interactive", "stop"]
    assert wait_for(lambda: not is_alive(server_pid), timeout=5), "started Omnigent still running"
    assert not http_ok(f"{fake_omni.url}/health")


def test_an_open_ui_event_stream_never_holds_the_exit(root, fake_omni, tmp_path):
    """A browser tab keeps `/api/events` open; stopping Omnimaestro must not wait for it to close."""
    server = subprocess.Popen([sys.executable, str(FAKE_OMNIGENT), str(fake_omni.port)])
    try:
        assert wait_for(lambda: http_ok(f"{fake_omni.url}/health"))
        proc, ui = run_omnimaestro(root, fake_omni.url, tmp_path)
        with urllib.request.urlopen(ui + "api/events", timeout=30) as stream:
            assert stream.readline().startswith(b"data:")  # subscribed and held open, like the UI
            proc.send_signal(signal.SIGTERM)
            assert proc.wait(timeout=15) == 0
    finally:
        server.terminate()
        server.wait()


def test_omnigent_that_never_comes_up_fails_and_is_still_stopped(fake_omni, monkeypatch):
    monkeypatch.setenv("FAKE_OMNI_START_SERVER", "0")
    with pytest.raises(OmnigentError, match="did not become reachable"):
        with ensure_omnigent(fake_omni.url, start_timeout=1):
            pass
    assert calls(fake_omni) == ["start --no-open --non-interactive", "stop"]


def test_missing_omni_command_fails_clearly(monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(OmnigentError, match="`omni` command is not on PATH"):
        with ensure_omnigent(f"http://127.0.0.1:{free_port()}"):
            pass


def test_two_startups_register_each_agent_and_project_once(root, fake_omni, tmp_path):
    server = subprocess.Popen([sys.executable, str(FAKE_OMNIGENT), str(fake_omni.port)])
    try:
        assert wait_for(lambda: http_ok(f"{fake_omni.url}/health"))
        ui_port = free_port()  # the MCP URL baked into the bundles depends on it
        for _ in range(2):
            proc, ui = run_omnimaestro(root, fake_omni.url, tmp_path, ui_port)
            proc.send_signal(signal.SIGINT)
            assert proc.wait(timeout=15) == 0
        agents = json.load(urllib.request.urlopen(f"{fake_omni.url}/v1/agents?scope=user&limit=50"))["data"]
        projects = json.load(urllib.request.urlopen(f"{fake_omni.url}/v1/projects"))["data"]
        assert sorted((a["name"], a["version"]) for a in agents) == sorted((name, 1) for name in AGENT_NAMES)
        assert [p["name"] for p in projects] == ["with-remote"]  # the only discovered Project
    finally:
        server.terminate()
        server.wait()
