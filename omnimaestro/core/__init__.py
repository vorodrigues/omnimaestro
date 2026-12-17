"""The reconciliation engine: one authority over the vault, an inbox, effect executors (SPEC-1-1)."""

from omnimaestro.core.authority import Engine, EngineError

__all__ = ["Engine", "EngineError"]
