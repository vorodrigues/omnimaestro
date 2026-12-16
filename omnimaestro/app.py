from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from omnimaestro.config import Config
from omnimaestro.projects import Project

STATIC_DIR = Path(__file__).parent / "static"


def create_app(config: Config, projects: list[Project]) -> FastAPI:
    if not (STATIC_DIR / "index.html").is_file():
        raise RuntimeError(f"UI not built ({STATIC_DIR} is missing); run `npm --prefix frontend install && npm --prefix frontend run build`")

    app = FastAPI(title="Omnimaestro")
    app.state.config = config
    app.state.projects = projects

    @app.get("/api/projects")
    def list_projects() -> list[dict]:
        return [{"name": p.name} for p in app.state.projects]

    # Mounted last so the API routes take precedence.
    app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="ui")
    return app
