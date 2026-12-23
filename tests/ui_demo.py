"""Serve the UI against a throwaway Root, for checking it in a browser (not a test). Never touches a real Omnigent.

    uv run python tests/ui_demo.py static DIR PORT   # crafted vault, every card state; board only (no engine); PLAN-010: cell heights
    uv run python tests/ui_demo.py live DIR PORT     # the engine on the fake Omnigent; `with-remote` and `gamma`

DIR must not exist. The index and worktrees go to DIR/xdg-state, git ignores the user's config. In `live`, play an
agent through MCP: `curl -X POST :PORT/mcp -H 'X-Omnimaestro-Session: <session_id from /api/board>' -d <tools/call>`; end its turn with `POST :PORT/demo/reply {session, text}`, ask a question with `POST :PORT/demo/ask {session, count?}` (1 item
by default, `count: 3` for three). `POST :PORT/demo/iterations` plays a new `with-remote` Plan to its Backlog and has its CARD-01
rejected 3 times (blocked; Retry it from the modal), while its CARD-03 runs its first attempt. `POST /demo/published` plays a
new one-card `with-remote` Plan to its open PR; `POST /demo/github {refuse, delay?, comments?, unreachable?}` makes the simulated
GitHub refuse the next Merge (a failing check, comments and a review) or accept it, answering after `delay` seconds; `comments`
gives the PR a comment, `unreachable` makes every `gh pr view` fail. `POST /demo/unpushed {plan}` leaves a commit of that Plan
unpushed (its pushes then fail: the push URL of `with-remote` goes nowhere). `POST /demo/revision {plan, to}` plays the latest revision of that Plan (after `Request changes` or `Fix issues`): its specifier submits a SPEC, approved, and its planner a PLAN
(CARD-02), left under review (`to: planning`) or approved, its cards created (`to: cards`).
"""

import asyncio
import os
import sys
from pathlib import Path

os.environ["GIT_CONFIG_GLOBAL"] = os.devnull
os.environ["GIT_CONFIG_NOSYSTEM"] = "1"


def seed_static(root: Path) -> None:
    from test_api_board import QUESTION, ago, new_project, spec, write_plan
    from omnimaestro.vault import Card, Document, HeldAnswer, LogEntry

    alpha = new_project(root, "with-remote")
    write_plan(alpha, 1, "ingestao", spec(ago(hours=2), title="Ingestão de pedidos"), Document("approved", "plan-1", ago(days=3), "# PLAN\n"), [
        Card("CARD-01", "Bronze", column="done", updated_at=ago(hours=1)),
        Card("CARD-02", "Silver", column="executing", depends_on=["CARD-01"], updated_at=ago(minutes=30), generator_session_id="gen-2"),
        Card("CARD-03", "Gold", column="reviewing", iteration=1, depends_on=["CARD-02"], updated_at=ago(minutes=10),
             generator_session_id="gen-3", evaluator_session_ids=["eval-3"], review_start=0),
        Card("CARD-04", "Dashboards", depends_on=["CARD-03"], updated_at=ago(days=5)),
    ])
    write_plan(alpha, 2, "relatorios", spec(ago(days=3), status="under_review", title="Relatórios"))
    vault = write_plan(alpha, 3, "cards", spec(ago(hours=1), title="Card states"), Document("approved", "plan-3", ago(hours=1), "# PLAN\n"), [
        Card("CARD-01", "Question", column="executing", attention="question", question=QUESTION, updated_at=ago(minutes=1), generator_session_id="gen-1"),
        Card("CARD-02", "Retried", column="backlog", awaiting_slot=True, updated_at=ago(minutes=1)),
        Card("CARD-03", "Blocked", column="reviewing", attention="blocked", iteration=3, updated_at=ago(minutes=1), generator_session_id="gen-3",
             evaluator_session_ids=["eval-1"], review_start=0, alerts=["The session gen-3 never stopped; it was orphaned."],
             log=[LogEntry(3, "evaluator", "C1 failed", "rejected"), LogEntry(3, "blocked", "3 iterations without approval")]),
        Card("CARD-05", "Review timed out", column="reviewing", attention="blocked", updated_at=ago(minutes=1), generator_session_id="gen-5",
             evaluator_session_ids=["eval-5"], review_start=0,
             log=[LogEntry(0, "generator", "Built it."), LogEntry(0, "blocked", "Reviewing exceeded its timeout of 3600 seconds.")]),
    ])
    (vault.cards_dir / "CARD-04-broken.md").write_text("---\nid: CARD-04\ncolumn: sideways\n---\n# CARD-04: Broken\n")
    held = HeldAnswer("spec-session", "elicit_0", "Qual catálogo?", {"Qual catálogo?": "main"}, "accept", ago(minutes=1))
    write_plan(alpha, 4, "revisao", spec(ago(minutes=3), status="under_development", title="Held answer and blocked PLAN", held_answers=[held]),
               Document("under_development", "plan-4", ago(minutes=2), "", attention="blocked", blocked_reason="The planner never submitted a valid PLAN"))
    write_plan(alpha, 5, "plano", spec(ago(minutes=9), title="PLAN under review"), Document("under_review", "plan-5", ago(minutes=8), "# PLAN\n"))
    write_plan(alpha, 6, "spec", spec(ago(minutes=5), status="under_review", title="SPEC under review"))
    # Collapsible rows (PLAN-2): each initial-expansion condition alone (cards in Backlog/Executing/Reviewing: PLAN-001;
    # SPEC/PLAN under development or review: PLAN-002, 005, 006; attention only: PLAN-007), none of them (PLAN-009, and
    # Project `delta`, collapsed), and a cell of 6 cards (PLAN-008 Backlog).
    def approved(n: int) -> Document:
        return Document("approved", f"plan-{n}", ago(hours=2), "# PLAN\n")

    write_plan(alpha, 7, "atencao", spec(ago(hours=2), title="Attention only"), approved(7), [
        Card("CARD-01", "Done, with a question", column="done", attention="question", question=QUESTION, updated_at=ago(minutes=20)),
    ])
    write_plan(alpha, 8, "seis", spec(ago(hours=2), title="Six cards in Backlog"), approved(8), [
        Card(f"CARD-0{k}", f"Backlog card {k}", updated_at=ago(minutes=k)) for k in range(1, 7)
    ])
    write_plan(alpha, 9, "concluido", spec(ago(hours=2), title="Finished"), approved(9), [
        Card("CARD-01", "Done", column="done", updated_at=ago(hours=1)),
    ])
    # Cell heights (PLAN-3): 8 short cards in Backlog and 3 taller (blocked, with a reason) in Executing, on one row.
    write_plan(alpha, 10, "alturas", spec(ago(hours=2), title="Cell heights"), approved(10), [
        *(Card(f"CARD-{k:02d}", f"Short {k}", updated_at=ago(minutes=k)) for k in range(1, 9)),
        *(Card(f"CARD-{k:02d}", f"Tall card {k} with a longer title", column="executing", attention="blocked", updated_at=ago(minutes=k),
               generator_session_id=f"gen-{k}", log=[LogEntry(0, "blocked", "Executing exceeded its timeout of 3600 seconds.")]) for k in range(9, 12)),
    ])
    write_plan(new_project(root, "delta"), 1, "pronto", spec(ago(hours=3), title="Finished too"), approved(1), [
        Card("CARD-01", "Done 1", column="done", updated_at=ago(hours=2)),
        Card("CARD-02", "Done 2", column="done", updated_at=ago(hours=2)),
    ])
    write_plan(new_project(root, "beta"), 1, "antigo", spec(ago(days=10), title="Old Plan"))
    new_project(root, "gamma")  # no Plans: hidden by the default Active filter


def committed_project(root: Path, name: str) -> Path:
    from test_api_board import new_project
    from test_core import out

    repo = new_project(root, name)
    (repo / "code.txt").write_text("line 1\n")
    out(repo, "add", "-A")
    out(repo, "-c", "user.name=Demo", "-c", "user.email=demo@localhost", "commit", "-q", "-m", "initial")
    out(repo, "-c", "init.defaultBranch=main", "push", "-q", "origin", "HEAD:main")
    out(repo, "branch", "-M", "main")
    return repo


async def serve(app, port: int) -> None:
    import uvicorn

    await uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, lifespan="off", log_level="warning")).serve()


def fake_controls(app, fake) -> None:
    """`POST /demo/reply {session, text}` ends the session's turn with that assistant message; `POST /demo/ask {session, count?}`
    gives it a pending AskUserQuestion of `count` items (the fake's hooks, for playing agents from the browser checks);
    `POST /demo/iterations` plays a card to blocked after 3 rejections."""
    from fastapi import Body
    import time

    from test_core_cards import assigned, evaluate, finish, generate, to_backlog
    from test_core import PROJECT, briefed, mcp, out, until
    from test_core_revisions import REVISION_PLAN, REVISION_SPEC
    from test_core_merge import ONE_CARD_PLAN
    from test_gitops import refuse_with_a_failed_check
    from omnimaestro.gitops import GitError

    asked = [
        {"question": "Which catalog should the tables use?", "header": "Catalog", "multiSelect": False,
         "options": [{"label": "main", "description": "The shared catalog"}, {"label": "dev", "description": "A sandbox"}]},
        {"question": "Which checks should run after each load?", "header": "Checks", "multiSelect": True,
         "options": [{"label": "Row count", "description": "Compare with the source"}, {"label": "Schema", "description": "Detect drift"}]},
        {"question": "How often should the job run?", "multiSelect": False,
         "options": [{"label": "Hourly", "description": ""}, {"label": "Daily", "description": "At 02:00"}]},
    ]

    def reply(body: dict = Body(...)) -> dict:
        fake.reply(body["session"], body["text"])
        return {}

    def ask(body: dict = Body(...)) -> dict:
        question = {"mode": "form", "message": "Claude has a question", "tool_name": "AskUserQuestion",
                    "ask_user_question": {"questions": asked[:body.get("count", 1)]}}
        elicitation = {"elicitation_id": f"elicit_demo_{len(fake.requests)}", "params": question}
        fake.sessions[body["session"]]["pending_elicitations"].append(elicitation)
        return elicitation

    async def iterations() -> dict:
        vault = await to_backlog(app, fake, title="Iterations")
        await assigned(app, vault, "CARD-01")
        for n in (1, 2, 3):
            await generate(app, fake, vault, "CARD-01", f"Try {n}.")
            await assigned(app, vault, "CARD-01", "evaluator", n)
            await evaluate(app, fake, vault, "CARD-01", "rejected")
        await until(lambda: vault.read_card("CARD-01").attention == "blocked")
        return {"plan": vault.number, "blocked": "CARD-01", "first_attempt": "CARD-03"}

    async def published() -> dict:
        vault = await to_backlog(app, fake, ONE_CARD_PLAN, title="Merge")
        await assigned(app, vault, "CARD-01")
        await finish(app, fake, vault, "CARD-01")
        history = app.state.registry.pr_states.history
        await until(lambda: history(vault))
        return {"plan": vault.number, "pull_request": history(vault)[-1]["url"]}

    async def revision(body: dict = Body(...)) -> dict:
        number, engine = int(body["plan"]), app.state.engine
        vault = app.state.registry.plan_vault(PROJECT, number)
        specifier = await briefed(vault, "SPEC")
        await mcp(app, specifier, "spec_submit", REVISION_SPEC)
        fake.reply(specifier, "SPEC submitted.")
        await engine.approve(PROJECT, number, "SPEC")
        planner = await briefed(vault, "PLAN")
        await mcp(app, planner, "plan_submit", REVISION_PLAN)
        fake.reply(planner, "PLAN submitted.")
        if body.get("to") == "cards":
            await engine.approve(PROJECT, number, "PLAN")
        return {"plan": number, "revision": vault.revision, "stage": vault.stage()}

    def github(body: dict = Body(...)) -> dict:
        prs = app.state.prs
        if body.get("refuse"):
            refuse_with_a_failed_check(prs)
        else:
            prs.refuse = None
        if body.get("comments"):
            prs.github["comments"] = [{"author": {"login": "carol"}, "body": "Please rename the loader column."}]
        view, delay = type(prs).view, float(body.get("delay", 0))

        def answer(repo, url):
            time.sleep(delay)
            if body.get("unreachable"):
                raise GitError("gh pr view failed: could not resolve host: api.github.com")
            return view(prs, repo, url)

        prs.view = answer
        return {}

    def unpushed(body: dict = Body(...)) -> dict:
        worktree = app.state.registry.gits[PROJECT].plan_worktree(int(body["plan"]))
        out(worktree, "remote", "set-url", "--push", "origin", str(worktree / "nowhere.git"))
        out(worktree, "-c", "user.name=Demo", "-c", "user.email=demo@localhost", "commit", "-q", "--allow-empty", "-m", "unpushed")
        return {}

    routes = (("/demo/reply", reply), ("/demo/ask", ask), ("/demo/iterations", iterations), ("/demo/published", published), ("/demo/github", github),
              ("/demo/revision", revision), ("/demo/unpushed", unpushed))
    for path, handler in routes:
        app.add_api_route(path, handler, methods=["POST"])
        app.router.routes.insert(0, app.router.routes.pop())  # ahead of the UI mount at `/`


async def live(root: Path, port: int) -> None:
    from fake_omnigent import FakeOmnigent
    from test_core import running

    committed_project(root, "with-remote")
    committed_project(root, "gamma")
    fake = FakeOmnigent()
    fake.url = fake.start()
    print(f"fake Omnigent at {fake.url}", flush=True)
    try:
        async with running(root, fake, "--port", str(port), tick_interval=1.0) as app:
            fake_controls(app, fake)
            print(f"UI at http://127.0.0.1:{port}", flush=True)
            await serve(app, port)
    finally:
        fake.stop()


def main() -> None:
    mode, directory, port = sys.argv[1], Path(sys.argv[2]).resolve(), int(sys.argv[3])
    directory.mkdir(parents=True)
    os.environ["XDG_STATE_HOME"] = str(directory / "xdg-state")
    root = directory / "root"
    root.mkdir()
    sys.path.insert(0, str(Path(__file__).parent))
    if mode == "static":
        from omnimaestro.app import create_app
        from omnimaestro.cli import parse_config
        from omnimaestro.projects import discover_projects

        seed_static(root)
        print(f"UI at http://127.0.0.1:{port}", flush=True)
        # No Omnigent behind the static board: an unreachable URL, so nothing ever reaches a real server (default :6767).
        config = parse_config(["--root", str(root), "--port", str(port), "--omnigent-url", "http://127.0.0.1:9"])
        asyncio.run(serve(create_app(config, discover_projects(root)), port))
    else:
        asyncio.run(live(root, port))


if __name__ == "__main__":
    main()
