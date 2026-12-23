"""Keeps the Mac awake while agents are active (SPEC-3 "Máquina acordada").

The assertion is a `caffeinate -i -w <server pid>` child: `-i` prevents idle system sleep, and `-w` ends it when the
server process exits, even abnormally. Outside macOS nothing happens.
"""

from __future__ import annotations

import os
import sys
from subprocess import DEVNULL, Popen

PLATFORM = sys.platform  # tests set another one so the suite never holds a real assertion


class KeepAwake:
    def __init__(self):
        self.argv = ["caffeinate", "-i", "-w", str(os.getpid())]
        self.process: Popen | None = None

    def hold(self, active: bool) -> None:
        """Hold the assertion while `active`; release it otherwise."""
        if PLATFORM != "darwin":
            return
        if active and self.process is None:
            self.process = Popen(self.argv, stdin=DEVNULL, stdout=DEVNULL, stderr=DEVNULL)
        elif not active and self.process is not None:
            self.process.terminate()
            self.process.wait()
            self.process = None

    def release(self) -> None:
        self.hold(False)
