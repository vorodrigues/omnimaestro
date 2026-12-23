"""The sleep assertion (SPEC-3 "Máquina acordada"): held while an agent slot is in use, never outliving the server."""

import asyncio
import os
import signal
import subprocess
import sys

import pytest

from omnimaestro import awake
from conftest import is_alive, wait_for
from test_core import DESCRIPTION, PROJECT, SPEC_BODY, TITLE, briefed, mcp, project, fake, running, until  # noqa: F401 (fixtures)


class FakeProcess:
    def __init__(self, argv, **kwargs):
        self.argv, self.running = argv, True

    def terminate(self):
        self.running = False

    def wait(self):
        return 0


def test_the_assertion_follows_the_active_agents_dies_with_the_server_and_does_nothing_outside_macos(project, fake, monkeypatch):
    started: list[FakeProcess] = []
    monkeypatch.setattr(awake, "Popen", lambda argv, **kwargs: started.append(FakeProcess(argv)) or started[-1])
    monkeypatch.setattr(awake, "PLATFORM", "darwin")

    async def scenario():
        async with running(project.parent, fake) as app:
            engine = app.state.engine
            await until(lambda: engine.active_sessions() == 0)
            assert started == []
            vault = await engine.create_plan(PROJECT, TITLE, DESCRIPTION)  # 0 -> 1: the specifier
            specifier = await briefed(vault, "SPEC")
            assert [(p.argv, p.running) for p in started] == [(["caffeinate", "-i", "-w", str(os.getpid())], True)]
            assert (await mcp(app, specifier, "spec_submit", SPEC_BODY))["isError"] is False  # 1 -> 0: under review
            await until(lambda: not started[0].running)
            assert engine.active_sessions() == 0 and len(started) == 1

    asyncio.run(scenario())

    # Outside macOS nothing is started.
    monkeypatch.setattr(awake, "PLATFORM", "linux")
    other = awake.KeepAwake()
    other.hold(True)
    assert other.process is None and len(started) == 1

    if sys.platform != "darwin":
        return
    # A real `caffeinate` held by a server killed abruptly (SIGKILL: no cleanup runs) ends with it.
    server = subprocess.Popen(
        [sys.executable, "-c", "import time; from omnimaestro.awake import KeepAwake\n"
         "k = KeepAwake(); k.hold(True); print(k.process.pid, flush=True); time.sleep(60)"],
        stdout=subprocess.PIPE, text=True,
    )
    caffeinate = int(server.stdout.readline())
    try:
        assert is_alive(caffeinate)
        server.send_signal(signal.SIGKILL)
        server.wait()
        assert wait_for(lambda: not is_alive(caffeinate), timeout=10), "the assertion outlived the server"
    finally:
        if is_alive(caffeinate):
            os.kill(caffeinate, signal.SIGTERM)
