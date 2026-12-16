# /// script
# requires-python = ">=3.11"
# dependencies = ["websockets>=13"]
# ///
"""Attach read-only to a session terminal over the Omnigent WS API (spike only).

Usage: uv run terminal_probe.py <session_id> [terminal_id] [--seconds 5] [--server http://127.0.0.1:6767]
Prints frame stats and the ANSI-stripped tail of the captured output.
"""

import argparse
import asyncio
import json
import re
import urllib.request

import websockets


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("session_id")
    ap.add_argument("terminal_id", nargs="?", default="terminal_claude_main")
    ap.add_argument("--seconds", type=float, default=5)
    ap.add_argument("--server", default="http://127.0.0.1:6767")
    a = ap.parse_args()

    listing = json.load(urllib.request.urlopen(
        f"{a.server}/v1/sessions/{a.session_id}/resources/terminals"))
    print("terminals:", [t["id"] for t in listing["data"]])

    ws_url = a.server.replace("http", "ws", 1) + (
        f"/v1/sessions/{a.session_id}/resources/terminals/{a.terminal_id}/attach?read_only=true")
    binary, text, chunks = 0, 0, []
    async with websockets.connect(ws_url, max_size=None) as ws:
        await ws.send(json.dumps({"type": "resize", "cols": 120, "rows": 40}))
        try:
            async with asyncio.timeout(a.seconds):
                async for frame in ws:
                    if isinstance(frame, bytes):
                        binary += 1
                        chunks.append(frame)
                    else:
                        text += 1
                        print("text frame:", frame[:200])
        except TimeoutError:
            pass
    raw = b"".join(chunks).decode(errors="replace")
    plain = re.sub(r"\x1b\[[0-9;?<>=]*[ -/]*[@-~]|\x1b[()][A-Za-z0-9]|\x1b[=>78]|\x1b\][^\x07]*\x07", "", raw)
    print(f"binary_frames={binary} text_frames={text} bytes={len(raw)}")
    print("---- tail (ANSI stripped) ----")
    print("\n".join(l.rstrip() for l in plain.splitlines() if l.strip())[-1500:])


asyncio.run(main())
