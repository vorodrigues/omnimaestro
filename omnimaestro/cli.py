import argparse
import logging
import os
import signal
import sys
from pathlib import Path

import uvicorn

from omnimaestro.agents import setup_omnigent
from omnimaestro.app import create_app
from omnimaestro.config import Config, SmtpConfig
from omnimaestro.gmail import GmailCredentialsError
from omnimaestro.omnigent import OmnigentError, ensure_omnigent
from omnimaestro.projects import discover_projects
from omnimaestro.vault import init_project_vault

log = logging.getLogger("omnimaestro")
SHUTDOWN_GRACE = 3  # seconds the server waits for open connections when stopping


def _positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError(f"must be >= 1, got {number}")
    return number


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="omnimaestro",
        description="Local agentic factory: a Kanban that drives an SDD cycle over the Projects in a Root, running agents through Omnigent.",
    )
    parser.add_argument("--root", required=True, type=Path, metavar="DIR", help="Root directory containing the Projects (required)")
    parser.add_argument(
        "--omnigent-url",
        metavar="URL",
        default="http://localhost:6767",
        help="Omnigent server URL; if none is reachable, one is started and stopped on exit (default: %(default)s)",
    )
    parser.add_argument("--port", type=int, metavar="N", default=6868, help="Port of the Omnimaestro UI/API (default: %(default)s)")
    parser.add_argument(
        "--max-concurrent-agents",
        type=_positive_int,
        metavar="N",
        default=8,
        help="Global limit of simultaneously active agent sessions (default: %(default)s)",
    )
    parser.add_argument(
        "--no-vault-versioning",
        action="store_true",
        help="Keep the vault out of version control (default: off)",
    )

    smtp = parser.add_argument_group("email (SMTP)", "Each option can also be set through the environment variable shown.")
    env = os.environ.get
    smtp.add_argument("--smtp-host", metavar="HOST", default=env("OMNIMAESTRO_SMTP_HOST"), help="SMTP host [env: OMNIMAESTRO_SMTP_HOST]")
    smtp.add_argument("--smtp-port", type=int, metavar="PORT", default=env("OMNIMAESTRO_SMTP_PORT"), help="SMTP port [env: OMNIMAESTRO_SMTP_PORT]")
    smtp.add_argument("--smtp-username", metavar="USER", default=env("OMNIMAESTRO_SMTP_USERNAME"), help="SMTP username [env: OMNIMAESTRO_SMTP_USERNAME]")
    smtp.add_argument("--smtp-password", metavar="PASSWORD", default=env("OMNIMAESTRO_SMTP_PASSWORD"), help="SMTP password [env: OMNIMAESTRO_SMTP_PASSWORD]")
    smtp.add_argument("--smtp-from", metavar="ADDR", default=env("OMNIMAESTRO_SMTP_FROM"), help="Sender address [env: OMNIMAESTRO_SMTP_FROM]")
    smtp.add_argument("--smtp-to", metavar="ADDR", default=env("OMNIMAESTRO_SMTP_TO"), help="Recipient address [env: OMNIMAESTRO_SMTP_TO]")
    smtp.add_argument(
        "--smtp-starttls",
        action="store_true",
        default=_env_flag("OMNIMAESTRO_SMTP_STARTTLS"),
        help="Use STARTTLS [env: OMNIMAESTRO_SMTP_STARTTLS=1|true|yes|on]",
    )

    gmail = parser.add_argument_group("email (Gmail)", "Sends through the Gmail API with the gcloud Application Default Credentials.")
    gmail.add_argument(
        "--email",
        metavar="ADDR",
        default=env("OMNIMAESTRO_EMAIL"),
        help="Gmail address that sends and receives the emails; exclusive with --smtp-host [env: OMNIMAESTRO_EMAIL]",
    )
    return parser


def parse_config(argv: list[str] | None = None) -> Config:
    parser = build_parser()
    args = parser.parse_args(argv)
    root = args.root.expanduser().resolve()
    if not root.is_dir():
        parser.error(f"--root {args.root} is not an existing directory")
    if args.email and args.smtp_host:
        parser.error("--email and --smtp-host are mutually exclusive (also through OMNIMAESTRO_EMAIL and OMNIMAESTRO_SMTP_HOST)")
    if args.smtp_host and not (args.smtp_from and args.smtp_to):
        parser.error("--smtp-host requires --smtp-from and --smtp-to (or OMNIMAESTRO_SMTP_FROM and OMNIMAESTRO_SMTP_TO)")
    return Config(
        root=root,
        omnigent_url=args.omnigent_url.rstrip("/"),
        port=args.port,
        max_concurrent_agents=args.max_concurrent_agents,
        vault_versioning=not args.no_vault_versioning,
        smtp=SmtpConfig(
            host=args.smtp_host,
            port=args.smtp_port,
            username=args.smtp_username,
            password=args.smtp_password,
            from_addr=args.smtp_from,
            to_addr=args.smtp_to,
            starttls=args.smtp_starttls,
        ),
        email=args.email,
    )


def main(argv: list[str] | None = None) -> None:
    config = parse_config(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    projects = discover_projects(config.root)
    for project in projects:
        init_project_vault(project.path, config.vault_versioning)
    try:
        app = create_app(config, projects)  # with --email, validates the credentials
    except GmailCredentialsError as error:
        sys.exit(f"omnimaestro: error: {error}")
    # Turn SIGTERM into an exception so the stack unwinds and a started Omnigent is stopped.
    signal.signal(signal.SIGTERM, lambda signum, frame: sys.exit(0))
    try:
        with ensure_omnigent(config.omnigent_url):
            app.state.omnigent = setup_omnigent(config, projects)
            log.info("Omnimaestro UI at http://localhost:%d", config.port)
            # Open UI streams (`/api/events`, chat) never end on their own: without a bound, a stop waits for every tab.
            uvicorn.run(app, host="127.0.0.1", port=config.port, log_level="warning", timeout_graceful_shutdown=SHUTDOWN_GRACE)
    except KeyboardInterrupt:
        pass
    except OmnigentError as error:
        sys.exit(f"omnimaestro: error: {error}")
