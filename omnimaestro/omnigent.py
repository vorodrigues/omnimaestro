import logging
import shutil
import subprocess
import time
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager

log = logging.getLogger(__name__)

# `omni start` (server + host daemon) instead of a bare `omni server`: sessions require a registered host.
START_COMMAND = ["omni", "start", "--no-open", "--non-interactive"]
STOP_COMMAND = ["omni", "stop"]


class OmnigentError(Exception):
    pass


def is_reachable(url: str) -> bool:
    try:
        with urllib.request.urlopen(f"{url.rstrip('/')}/health", timeout=2) as response:
            return response.status == 200
    except OSError:
        return False


@contextmanager
def ensure_omnigent(url: str, start_timeout: float = 60.0) -> Iterator[None]:
    """Use the Omnigent at `url`; if none is reachable, start one and stop it on exit."""
    if is_reachable(url):
        log.info("Using the Omnigent server at %s", url)
        yield
        return

    if shutil.which("omni") is None:
        raise OmnigentError(f"No Omnigent server reachable at {url} and the `omni` command is not on PATH")
    log.info("No Omnigent server reachable at %s; starting one with `%s`", url, " ".join(START_COMMAND))
    try:
        if subprocess.run(START_COMMAND).returncode != 0:
            raise OmnigentError(f"`{' '.join(START_COMMAND)}` failed")
        deadline = time.monotonic() + start_timeout
        while not is_reachable(url):
            if time.monotonic() > deadline:
                raise OmnigentError(f"Started Omnigent, but it did not become reachable at {url} within {start_timeout:.0f}s")
            time.sleep(0.5)
        log.info("Omnigent server is up at %s", url)
        yield
    finally:
        log.info("Stopping the Omnigent started by Omnimaestro with `%s`", " ".join(STOP_COMMAND))
        subprocess.run(STOP_COMMAND, check=False)
