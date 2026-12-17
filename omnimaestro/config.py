from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class SmtpConfig:
    host: str | None
    port: int | None
    username: str | None
    password: str | None
    from_addr: str | None
    to_addr: str | None
    starttls: bool


@dataclass(frozen=True)
class Config:
    root: Path
    omnigent_url: str
    port: int
    max_concurrent_agents: int
    vault_versioning: bool
    smtp: SmtpConfig
    # Engine robustness (Symphony-style); not startup options. Durations in seconds.
    # A failed session start is retried after min(base * factor ** (attempt - 1), max) until the attempts run out.
    session_start_attempts: int = 5
    session_start_base_delay: float = 10.0
    session_start_backoff_factor: float = 2.0
    session_start_max_delay: float = 300.0
    # A card that stays longer than this in a stage (without a pending question) is blocked.
    executing_timeout: float = 4 * 3600.0
    reviewing_timeout: float = 3600.0
    # Periodic reconcile tick (Symphony poll loop): dispatch what fits, re-check the turn ends of active cards.
    tick_interval: float = 30.0
    # An owed email that keeps failing is retried with the backoff above for this long, then dropped (logged).
    email_retry_window: float = 24 * 3600.0
    # "reconcile": the single-authority engine (omnimaestro.core); "legacy": the event-driven engine, until Phase 10 removes it.
    engine: str = "reconcile"
