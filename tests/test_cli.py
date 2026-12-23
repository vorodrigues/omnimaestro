import subprocess
import sys
from pathlib import Path

import pytest

from omnimaestro.cli import parse_config

OMNIMAESTRO = str(Path(sys.executable).parent / "omnimaestro")


def test_help_lists_every_startup_option_with_defaults():
    result = subprocess.run([OMNIMAESTRO, "--help"], capture_output=True, text=True, check=True)
    help_text = " ".join(result.stdout.split())
    for expected in [
        "--root DIR Root directory containing the Projects (required)",
        "--omnigent-url URL",
        "(default: http://localhost:6767)",
        "--port N Port of the Omnimaestro UI/API (default: 6868)",
        "--max-concurrent-agents N",
        "(default: 8)",
        "--no-vault-versioning Keep the vault out of version control (default: off)",
    ]:
        assert expected in help_text
    for option in ["host", "port", "username", "password", "from", "to", "starttls"]:
        assert f"--smtp-{option}" in help_text
        assert f"OMNIMAESTRO_SMTP_{option.upper()}" in help_text


def test_missing_root_fails_with_clear_message():
    result = subprocess.run([OMNIMAESTRO], capture_output=True, text=True)
    assert result.returncode == 2
    assert "omnimaestro: error: the following arguments are required: --root" in result.stderr


def test_root_must_be_an_existing_directory(tmp_path):
    result = subprocess.run([OMNIMAESTRO, "--root", str(tmp_path / "missing")], capture_output=True, text=True)
    assert result.returncode == 2
    assert "is not an existing directory" in result.stderr


def test_defaults(tmp_path, monkeypatch):
    for name in ["HOST", "PORT", "USERNAME", "PASSWORD", "FROM", "TO", "STARTTLS"]:
        monkeypatch.delenv(f"OMNIMAESTRO_SMTP_{name}", raising=False)
    config = parse_config(["--root", str(tmp_path)])
    assert config.root == tmp_path.resolve()
    assert config.omnigent_url == "http://localhost:6767"
    assert config.port == 6868
    assert config.max_concurrent_agents == 8
    assert config.vault_versioning is True
    assert config.smtp.host is None and config.smtp.port is None and config.smtp.starttls is False


def test_smtp_from_environment_and_flags_override(tmp_path, monkeypatch):
    env = {"HOST": "smtp.local", "PORT": "2525", "USERNAME": "bot", "PASSWORD": "secret",
           "FROM": "bot@local", "TO": "me@local", "STARTTLS": "true"}
    for name, value in env.items():
        monkeypatch.setenv(f"OMNIMAESTRO_SMTP_{name}", value)

    smtp = parse_config(["--root", str(tmp_path)]).smtp
    assert (smtp.host, smtp.port, smtp.username, smtp.password, smtp.from_addr, smtp.to_addr, smtp.starttls) == (
        "smtp.local", 2525, "bot", "secret", "bot@local", "me@local", True)

    config = parse_config(["--root", str(tmp_path), "--smtp-host", "other", "--smtp-port", "25", "--no-vault-versioning"])
    assert (config.smtp.host, config.smtp.port, config.vault_versioning) == ("other", 25, False)


def test_smtp_host_without_sender_or_recipient_fails(tmp_path, capsys):
    with pytest.raises(SystemExit) as exit_info:
        parse_config(["--root", str(tmp_path), "--smtp-host", "smtp.example.com", "--smtp-to", "me@example.com"])
    assert exit_info.value.code == 2
    assert "--smtp-host requires --smtp-from and --smtp-to" in capsys.readouterr().err


def test_email_with_smtp_host_fails_with_clear_message(tmp_path, capsys):
    with pytest.raises(SystemExit) as exit_info:
        parse_config(["--root", str(tmp_path), "--email", "me@example.com", "--smtp-host", "smtp.example.com"])
    assert exit_info.value.code == 2
    assert "--email and --smtp-host are mutually exclusive" in capsys.readouterr().err
