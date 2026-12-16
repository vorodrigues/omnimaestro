from fastapi.testclient import TestClient

from omnimaestro.app import create_app
from omnimaestro.cli import parse_config
from omnimaestro.projects import discover_projects


def test_serves_ui_and_discovered_projects(root):
    client = TestClient(create_app(parse_config(["--root", str(root)]), discover_projects(root)))

    ui = client.get("/")
    assert ui.status_code == 200
    assert '<div id="root"></div>' in ui.text
    assert client.get("/api/projects").json() == [{"name": "with-remote"}]
