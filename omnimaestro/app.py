from functools import partial
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from omnimaestro.config import Config
from omnimaestro.events import EventBus
from omnimaestro.gitops import default_worktrees_dir
from omnimaestro.index import Index, default_index_path
from omnimaestro.mcp_server import OmnimaestroTools, mcp_router
from omnimaestro.notifications import Notifier
from omnimaestro.projects import Project
from omnimaestro.registry import Registry

STATIC_DIR = Path(__file__).parent / "static"


def create_app(config: Config, projects: list[Project]) -> FastAPI:
    if not (STATIC_DIR / "index.html").is_file():
        raise RuntimeError(f"UI not built ({STATIC_DIR} is missing); run `npm --prefix frontend install && npm --prefix frontend run build`")

    app = FastAPI(title="Omnimaestro")
    app.state.config = config
    app.state.projects = projects
    app.state.index = Index(default_index_path(config.root))
    app.state.registry = Registry(projects, app.state.index, default_worktrees_dir(config.root), versioning=config.vault_versioning)
    # The files are the source of truth: the index starts from them.
    app.state.registry.rebuild_index()
    app.state.events = EventBus()
    app.state.notifier = Notifier.from_config(config)
    app.state.events.subscribe(partial(app.state.notifier.on_event, app.state.registry))
    app.include_router(mcp_router(OmnimaestroTools(app.state.registry, app.state.events)))

    @app.get("/api/projects")
    def list_projects() -> list[dict]:
        return [{"name": p.name} for p in app.state.projects]

    # Mounted last so the API routes take precedence.
    app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="ui")
    return app
