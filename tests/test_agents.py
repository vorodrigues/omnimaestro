"""Agent bundles (content, MCP rendering, Omnigent validation) and their idempotent registration."""

import asyncio
import hashlib
import io
import json
import re
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest
import yaml

from fake_omnigent import HOST_ID, FakeOmnigent
from omnimaestro.agents import AGENT_NAMES, EVALUATOR, GENERATOR, PLANNER, SPECIFIER, build_bundle, register, tool_name
from omnimaestro.omnigent import OmnigentError
from omnimaestro.omnigent_client import OmnigentClient
from omnimaestro.plan_parser import parse_plan
from omnimaestro.projects import Project

ROLE_TOOLS = {
    SPECIFIER: ["spec_submit"],
    PLANNER: ["plan_submit"],
    GENERATOR: ["card_check_task", "card_submit"],
    EVALUATOR: ["card_set_criterion"],
}
ALL_TOOLS = ["spec_submit", "plan_submit", "card_check_task", "card_set_criterion", "card_submit"]


def bundle_files(name: str, port: int = 6868) -> dict[str, bytes]:
    with tarfile.open(fileobj=io.BytesIO(build_bundle(name, port)), mode="r:gz") as tar:
        return {m.name: tar.extractfile(m).read() for m in tar.getmembers()}


def prompt(name: str) -> str:
    return bundle_files(name)["PROMPT.md"].decode()


@pytest.mark.parametrize("name", AGENT_NAMES)
def test_bundle_layout_and_mcp_declaration(name):
    files = bundle_files(name, 7001)
    assert sorted(files) == [".mcp.json", "PROMPT.md", "config.yaml", "skills/omnimaestro-mcp/SKILL.md"]
    config = yaml.safe_load(files["config.yaml"])
    assert config["name"] == name
    assert config["executor"] == {"type": "omnigent", "config": {"harness": "claude-native", "permission_mode": "auto"}}
    assert config["instructions"] == "PROMPT.md"
    assert config["os_env"] == {"type": "caller_process", "cwd": ".", "sandbox": {"type": "none"}}
    assert json.loads(files[".mcp.json"]) == {
        "mcpServers": {
            "omnimaestro": {
                "type": "http",
                "url": "http://127.0.0.1:7001/mcp",
                "headers": {"X-Omnimaestro-Session": "${OMNIGENT_TERMINAL_LAUNCH_SESSION_ID}"},
            }
        }
    }


def test_bundles_are_deterministic_and_the_port_is_rendered():
    assert build_bundle(GENERATOR, 6868) == build_bundle(GENERATOR, 6868)
    assert build_bundle(GENERATOR, 6868) != build_bundle(GENERATOR, 6869)


@pytest.mark.parametrize("name", AGENT_NAMES)
def test_prompt_instructs_tools_questions_and_language(name):
    text = prompt(name)
    for tool in ALL_TOOLS:
        assert (tool_name(name, tool) in text) == (tool in ROLE_TOOLS[name]), tool
    assert f"mcp__plugin_{name}_omnimaestro__" in text
    assert "AskUserQuestion" in text
    assert "## Language" in text and "## Precedence" in text
    assert not re.search(r"[À-ÿ]", text), "prompts are EN-US"


def test_generator_and_evaluator_prompts_fix_the_final_json():
    assert '{"status": "completed", "summary": ' in prompt(GENERATOR)
    evaluator = prompt(EVALUATOR)
    assert '{"verdict": "approved", "criteria": [{"id": "C1", "result": "passed", "evidence": ' in evaluator
    for word in ("rejected", "failed", "`C<n>`"):
        assert word in evaluator


def test_specifier_converses_before_submitting_without_frontmatter():
    text = prompt(SPECIFIER)
    assert "until every agreement is closed" in text
    assert "without YAML frontmatter" in text


@pytest.mark.parametrize("name, document", [(SPECIFIER, "SPEC"), (PLANNER, "PLAN")])
def test_document_agents_never_touch_the_plans_folder(name, document):
    text = prompt(name)
    assert "Never read or modify files under `.omnimaestro/plans/`" in text
    assert f"Change the {document} only through the MCP tools" in text
    assert "path of the Plan's" not in text  # their messages carry no vault paths


def test_planner_skeleton_is_a_valid_plan():
    skeleton = re.search(r"```markdown\n(.*?)\n```\n", prompt(PLANNER), re.S).group(1)
    plan = parse_plan(skeleton)
    assert [(c.id, c.depends_on) for c in plan.cards] == [("CARD-01", []), ("CARD-02", ["CARD-01"]), ("CARD-03", [])]
    assert "without YAML frontmatter" in prompt(PLANNER)


OMNIGENT_PYTHON = Path(shutil.which("omni") or "/nonexistent").resolve().parent / "python3"
VALIDATE = """
import sys
from omnigent.server.bundles import validate_agent_bundle
spec = validate_agent_bundle(sys.stdin.buffer.read(), enforce_handler_allowlist=True)
print(spec.name, spec.executor.config["harness"], len(spec.instructions), [s.name for s in spec.skills])
"""


@pytest.mark.skipif(not OMNIGENT_PYTHON.is_file(), reason="Omnigent is not installed")
@pytest.mark.parametrize("name", AGENT_NAMES)
def test_bundle_passes_omnigent_validation(name, tmp_path):
    """The validator `POST /v1/agents` runs, from the installed Omnigent; it never contacts a server."""
    result = subprocess.run([str(OMNIGENT_PYTHON), "-I", "-c", VALIDATE], input=build_bundle(name, 6868), capture_output=True, cwd=tmp_path)
    assert result.returncode == 0, result.stderr.decode()
    assert result.stdout.decode().split()[:2] == [name, "claude-native"]
    assert "['omnimaestro-mcp']" in result.stdout.decode()


# --- Registration -----------------------------------------------------------


@pytest.fixture
def fake():
    fake = FakeOmnigent()
    fake.url = fake.start()
    yield fake
    fake.stop()


def run_register(fake, projects, port=6868, **kwargs):
    async def run():
        async with OmnigentClient(fake.url) as client:
            return await register(client, projects, port, **kwargs)

    return asyncio.run(run())


PROJECTS = [Project("alpha", Path("/x/alpha")), Project("beta", Path("/x/beta"))]


def test_registering_twice_gives_one_agent_and_one_project_each(fake):
    first = run_register(fake, PROJECTS)
    second = run_register(fake, PROJECTS)

    assert first == second
    assert first.host_id == HOST_ID
    assert first.agent_ids == {name: hashlib.sha256(f"installed:local\0{name}".encode()).hexdigest()[:32] for name in AGENT_NAMES}
    assert sorted(a["name"] for a in fake.agents.values()) == sorted(AGENT_NAMES)
    assert all(a["version"] == 1 for a in fake.agents.values())
    assert [p["name"] for p in fake.projects] == ["alpha", "beta"]
    assert first.project_ids == {p["name"]: p["id"] for p in fake.projects}
    assert len(fake.calls("POST", "/v1/projects")) == 2


def test_a_new_port_updates_the_same_agents(fake):
    first = run_register(fake, [])
    second = run_register(fake, [], port=7000)
    assert first.agent_ids == second.agent_ids
    assert all(a["version"] == 2 for a in fake.agents.values())
    assert "http://127.0.0.1:7000/mcp" in fake.agents[first.agent_ids[GENERATOR]]["files"][".mcp.json"]


def test_registration_waits_for_an_online_host_then_fails_clearly(fake):
    fake.hosts = []
    with pytest.raises(OmnigentError, match="No online Omnigent host with Claude Code"):
        run_register(fake, [], host_timeout=0.5)


def test_registration_error_is_reported(fake):
    fake.script("POST", "/v1/agents", 409, {"error": {"code": "conflict", "message": "'omnimaestro-specifier' is a server agent"}})
    with pytest.raises(OmnigentError, match="is a server agent"):
        run_register(fake, PROJECTS)
    assert fake.projects == []

