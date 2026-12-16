import logging

from omnimaestro.projects import discover_projects


def test_only_repos_with_remote_are_projects_and_others_are_logged(root, caplog):
    with caplog.at_level(logging.INFO, logger="omnimaestro.projects"):
        projects = discover_projects(root)

    assert [(p.name, p.path) for p in projects] == [("with-remote", root / "with-remote")]
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings == [
        f"Ignoring {root / 'no-remote'}: git repository without a remote",
        f"Ignoring {root / 'plain-folder'}: not a git repository",
    ]


def test_folder_inside_an_enclosing_repo_is_not_a_project(root, caplog):
    nested = root / "with-remote" / "sub"
    nested.mkdir()
    with caplog.at_level(logging.WARNING, logger="omnimaestro.projects"):
        assert discover_projects(root / "with-remote") == []
    assert f"Ignoring {nested}: not a git repository" in caplog.text
