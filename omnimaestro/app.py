from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from omnimaestro.api import api_router
from omnimaestro.config import Config
from omnimaestro.core import Engine
from omnimaestro.events import EventBus
from omnimaestro.gitops import default_worktrees_dir
from omnimaestro.index import Index, default_index_path
from omnimaestro.mcp_server import OmnimaestroTools, mcp_router
from omnimaestro.notifications import Notifier
from omnimaestro.omnigent_client import OmnigentClient
from omnimaestro.pr_state import PullRequestStates, default_pr_states_dir
from omnimaestro.projects import Project
from omnimaestro.registry import Registry

STATIC_DIR = Path(__file__).parent / "static"


def create_app(config: Config, projects: list[Project]) -> FastAPI:
    if not (STATIC_DIR / "index.html").is_file():
        raise RuntimeError(f"UI not built ({STATIC_DIR} is missing); run `npm --prefix frontend install && npm --prefix frontend run build`")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # `app.state.omnigent` is resolved by the CLI before the server starts; without it (an app serving
        # only the UI and MCP, as in tests) there is no engine.
        setup = getattr(app.state, "omnigent", None)
        app.state.engine = None
        if setup is None:
            yield
            return
        # A long-lived client on the server's loop.
        state = app.state
        client = OmnigentClient(state.config.omnigent_url, turn_settle=state.config.turn_settle)
        state.engine = Engine(state.registry, state.events, state.notifier, client, setup, state.config, tools)
        tools.route = state.engine.tool_call  # MCP calls go through the authority's inbox
        state.unsubscribe_notifier()  # the engine delivers the SPEC/PLAN submitted emails (owed until sent)
        await state.engine.start()
        try:
            yield
        finally:
            tools.route = None
            await state.engine.close()
            await client.aclose()
            state.notifier.close()

    app = FastAPI(title="Omnimaestro", lifespan=lifespan)
    app.state.config = config
    app.state.projects = projects
    app.state.index = Index(default_index_path(config.root))
    app.state.registry = Registry(
        projects, app.state.index, default_worktrees_dir(config.root), versioning=config.vault_versioning,
        pr_states=PullRequestStates(default_pr_states_dir(config.root)),
    )
    # The files are the source of truth: the index starts from them.
    app.state.registry.rebuild_index()
    app.state.events = EventBus()
    app.state.notifier = Notifier.from_config(config)
    app.state.unsubscribe_notifier = app.state.events.subscribe(partial(app.state.notifier.on_event, app.state.registry))
    tools = OmnimaestroTools(app.state.registry, app.state.events)
    app.include_router(mcp_router(tools))

    @app.get("/api/projects")
    def list_projects() -> list[dict]:
        return [{"name": p.name} for p in app.state.projects]

    app.include_router(api_router())

    # Mounted last so the API routes take precedence.
    app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="ui")
    return app
