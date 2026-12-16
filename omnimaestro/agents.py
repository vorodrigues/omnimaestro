"""The four Omnimaestro agent bundles and their idempotent registration in Omnigent."""

import asyncio
import gzip
import io
import json
import logging
import tarfile
import time
from dataclasses import dataclass
from pathlib import Path

from omnimaestro.config import Config
from omnimaestro.omnigent import OmnigentError
from omnimaestro.omnigent_client import OmnigentClient
from omnimaestro.projects import Project

log = logging.getLogger(__name__)

BUNDLES_DIR = Path(__file__).parent / "bundles"
SPECIFIER, PLANNER, GENERATOR, EVALUATOR = AGENT_NAMES = (
    "omnimaestro-specifier",
    "omnimaestro-planner",
    "omnimaestro-generator",
    "omnimaestro-evaluator",
)

# The Omnimaestro MCP server, mounted on the Omnimaestro port (Phase 5).
MCP_SERVER = "omnimaestro"
MCP_PATH = "/mcp"
SESSION_HEADER = "X-Omnimaestro-Session"
# Exported by Omnigent to the Claude Code process and expanded by Claude in `.mcp.json` headers.
SESSION_ENV_VAR = "OMNIGENT_TERMINAL_LAUNCH_SESSION_ID"

# Omnigent passes a bundle to Claude Code as `--plugin-dir` only when it has a `skills/` dir;
# that is what makes Claude load the bundle's `.mcp.json`. The skill itself is never used.
MARKER_SKILL = """---
name: omnimaestro-mcp
description: Marker that makes Omnigent load this bundle as a Claude Code plugin, for its .mcp.json. Not meant to be used.
disable-model-invocation: true
---
Not meant to be used; follow the system prompt.
"""


def mcp_url(port: int) -> str:
    return f"http://127.0.0.1:{port}{MCP_PATH}"


def tool_name(agent: str, tool: str) -> str:
    """Name under which the agent sees an Omnimaestro MCP tool (Claude Code plugin MCP naming)."""
    return f"mcp__plugin_{agent}_{MCP_SERVER}__{tool}"


def mcp_json(port: int) -> str:
    server = {"type": "http", "url": mcp_url(port), "headers": {SESSION_HEADER: f"${{{SESSION_ENV_VAR}}}"}}
    return json.dumps({"mcpServers": {MCP_SERVER: server}}, indent=2) + "\n"


def bundle_files(name: str, port: int) -> dict[str, bytes]:
    """Files of a bundle: the packaged ones plus the rendered `.mcp.json` and the marker skill."""
    source = BUNDLES_DIR / name
    # Hidden files (e.g. .DS_Store) would change the content and bump the agent version.
    paths = [p for p in sorted(source.rglob("*")) if p.is_file() and not p.name.startswith(".")]
    files = {str(path.relative_to(source)): path.read_bytes() for path in paths}
    files[".mcp.json"] = mcp_json(port).encode()
    files["skills/omnimaestro-mcp/SKILL.md"] = MARKER_SKILL.encode()
    return files


def build_bundle(name: str, port: int) -> bytes:
    """Deterministic `.tar.gz` of a bundle, with the MCP URL rendered for the Omnimaestro `port`."""
    buffer = io.BytesIO()
    with gzip.GzipFile(fileobj=buffer, mode="wb", mtime=0) as gz, tarfile.open(fileobj=gz, mode="w") as tar:
        for path, data in sorted(bundle_files(name, port).items()):
            info = tarfile.TarInfo(path)
            info.size, info.mode = len(data), 0o644
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


@dataclass(frozen=True)
class OmnigentSetup:
    """Omnigent ids resolved at startup, kept on `app.state.omnigent`."""

    host_id: str
    agent_ids: dict[str, str]  # agent name -> Omnigent agent id
    project_ids: dict[str, str]  # Project name -> Omnigent project id


async def register(client: OmnigentClient, projects: list[Project], port: int, host_timeout: float = 30.0) -> OmnigentSetup:
    """Install the four bundles and map each Project to an Omnigent project of the same name (idempotent)."""
    agent_ids = {}
    for name in AGENT_NAMES:
        agent = await client.install_agent(build_bundle(name, port))
        agent_ids[name] = agent["id"]
        log.info("Agent %s registered in Omnigent (id %s, version %s)", name, agent["id"], agent.get("version"))
    project_ids = {project.name: await client.ensure_project(project.name) for project in projects}

    # A just-started Omnigent registers its host a moment after the server answers.
    deadline = time.monotonic() + host_timeout
    while (host_id := await client.online_host_id()) is None:
        if time.monotonic() > deadline:
            raise OmnigentError(f"No online Omnigent host with Claude Code configured at {client.base_url} after {host_timeout:.0f}s")
        await asyncio.sleep(0.5)
    return OmnigentSetup(host_id=host_id, agent_ids=agent_ids, project_ids=project_ids)


def setup_omnigent(config: Config, projects: list[Project]) -> OmnigentSetup:
    async def run() -> OmnigentSetup:
        async with OmnigentClient(config.omnigent_url) as client:
            return await register(client, projects, config.port)

    return asyncio.run(run())
