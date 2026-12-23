import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest
from smtp_sink import SmtpSink

FAKE_OMNIGENT = Path(__file__).parent / "fake_omnigent.py"

# Fake `omni`: `start` spawns the fake Omnigent detached (like the real daemon) and records its pid;
# `stop` kills it. Every call is appended to calls.log. The real `omni` must never run in tests.
FAKE_OMNI = """#!{python}
import os, signal, subprocess, sys
from pathlib import Path

state = Path(os.environ["FAKE_OMNI_STATE"])
with open(state / "calls.log", "a") as log:
    log.write(" ".join(sys.argv[1:]) + "\\n")
if sys.argv[1] == "start" and os.environ.get("FAKE_OMNI_START_SERVER", "1") == "1":
    server = subprocess.Popen(
        [sys.executable, {server!r}, os.environ["FAKE_OMNI_PORT"]],
        start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    (state / "server.pid").write_text(str(server.pid))
elif sys.argv[1] == "stop" and (state / "server.pid").exists():
    os.kill(int((state / "server.pid").read_text()), signal.SIGTERM)
"""


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def is_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def wait_for(predicate, timeout: float = 30.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.2)
    return False


def http_ok(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=1) as response:
            return response.status == 200
    except OSError:
        return False


def git(*args: str) -> None:
    subprocess.run(["git", "-c", "init.defaultBranch=main", *args], check=True, capture_output=True)


@pytest.fixture(autouse=True)
def isolated_git_config(monkeypatch):
    """Tests never see the user's global/system git config: no identity, no init.defaultBranch, no global hooks."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


@pytest.fixture(autouse=True)
def isolated_state(tmp_path: Path, monkeypatch):
    """The index and worktrees of the apps under test (also in CLI subprocesses) never land in the user's state dir."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))


@pytest.fixture(autouse=True)
def no_smtp_from_environment(monkeypatch):
    """No real email from tests: the user's OMNIMAESTRO_SMTP_* variables never reach the apps under test."""
    for name in [name for name in os.environ if name.startswith("OMNIMAESTRO_SMTP_")]:
        monkeypatch.delenv(name)


@pytest.fixture(autouse=True)
def no_gmail_from_environment(tmp_path: Path, monkeypatch):
    """No real Gmail from tests: no OMNIMAESTRO_EMAIL, and ADC is looked up in an empty temporary gcloud config dir."""
    monkeypatch.delenv("OMNIMAESTRO_EMAIL", raising=False)
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    monkeypatch.setenv("CLOUDSDK_CONFIG", str(tmp_path / "gcloud"))


@pytest.fixture(autouse=True)
def no_sleep_assertion(monkeypatch):
    """The engines under test never start a real `caffeinate` (tests of the assertion set the platform back)."""
    monkeypatch.setattr("omnimaestro.awake.PLATFORM", "tests")


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """Root with a repo with a remote (local bare), a repo without a remote and a plain folder."""
    remote = tmp_path / "remote.git"
    git("init", "--bare", str(remote))
    root = tmp_path / "root"
    (root / "with-remote").mkdir(parents=True)
    git("init", str(root / "with-remote"))
    git("-C", str(root / "with-remote"), "remote", "add", "origin", str(remote))
    (root / "no-remote").mkdir()
    git("init", str(root / "no-remote"))
    (root / "plain-folder").mkdir()
    (root / "README.txt").write_text("files are not candidates")
    return root


@pytest.fixture
def fake_omni(tmp_path: Path, monkeypatch):
    """Puts a fake `omni` first on PATH; yields its state dir (calls.log, server.pid) and Omnigent port."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    omni = bin_dir / "omni"
    omni.write_text(FAKE_OMNI.format(python=sys.executable, server=str(FAKE_OMNIGENT)))
    omni.chmod(0o755)
    state = tmp_path / "omni-state"
    state.mkdir()
    port = free_port()
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_OMNI_STATE", str(state))
    monkeypatch.setenv("FAKE_OMNI_PORT", str(port))
    assert Path(subprocess.run(["which", "omni"], capture_output=True, text=True).stdout.strip()) == omni
    yield SimpleNamespace(state=state, port=port, url=f"http://127.0.0.1:{port}")
    pid_file = state / "server.pid"
    if pid_file.exists() and is_alive(int(pid_file.read_text())):
        os.kill(int(pid_file.read_text()), signal.SIGTERM)


@pytest.fixture
def smtp_sink():
    """Capture SMTP server on a free local port: `.messages`, `.envelopes`, `.logins`."""
    sink = SmtpSink()
    yield sink
    sink.close()
