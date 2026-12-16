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
