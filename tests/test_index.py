from pathlib import Path

from omnimaestro.index import Index, default_index_path
from omnimaestro.vault import LogEntry, OwedEffect, PlanVault, plan_dirs
from plan_samples import VALID_PLAN


def build_vaults(base: Path, index: Index) -> None:
    """Plans in every stage across two Projects, written through the vault (which keeps the index in sync)."""
    specifying = PlanVault.at(base / "alpha", 1, "specifying", "alpha", index)
    specifying.create(session_id="spec-1", title="Specifying")

    planning = PlanVault.at(base / "alpha", 2, "planning", "alpha", index)
    planning.create()
    planning.write_spec(body="# SPEC", status="approved")
    planning.write_plan(body=VALID_PLAN, status="under_review", session_id="plan-2", question={"session_id": "plan-2", "elicitation_id": "e1", "params": {}})

    executing = PlanVault.at(base / "beta", 1, "executing", "beta", index)
    executing.create()
    executing.write_spec(body="# SPEC", status="approved")
    executing.write_plan(body=VALID_PLAN, status="approved")
    executing.create_cards()
    executing.update_card("CARD-01", lambda card: (setattr(card, "column", "executing"), setattr(card, "generator_session_id", "gen-1")))
    executing.add_log_entry("CARD-01", LogEntry(0, "generator", "done"))
    blocked = [OwedEffect("interrupt", "interrupt-1", 0, {"session_id": "gen-2"}), OwedEffect("email", "email-1", 0, {"kind": "card_blocked"})]
    executing.update_card("CARD-02", lambda card: (setattr(card, "attention", "blocked"), setattr(card, "owed", blocked)))


def snapshot(index: Index) -> tuple:
    return index.projects(), index.plans(), index.cards(), index.plans("alpha"), index.cards("beta", 1)


def test_index_follows_vault_writes(tmp_path):
    index = Index(tmp_path / "state" / "index.sqlite")
    build_vaults(tmp_path / "vaults", index)

    assert index.projects() == ["alpha", "beta"]
    assert [(p["project"], p["id"], p["stage"], p["spec_status"], p["plan_status"]) for p in index.plans()] == [
        ("alpha", "PLAN-001", "specification", "under_development", None),
        ("alpha", "PLAN-002", "planning", "approved", "under_review"),
        ("beta", "PLAN-001", "execution", "approved", "approved"),
    ]
    assert [(p["title"], p["spec_attention"], p["plan_attention"]) for p in index.plans()] == [("Specifying", "none", None), (None, "none", "question"), (None, "none", "none")]
    cards = index.cards("beta", 1)
    assert [(c["id"], c["column"], c["attention"], c["depends_on"], c["generator_session_id"]) for c in cards] == [
        ("CARD-01", "executing", "none", [], "gen-1"),
        ("CARD-02", "backlog", "blocked", ["CARD-01"], None),
        ("CARD-03", "backlog", "none", ["CARD-01", "CARD-02"], None),
    ]
    assert all(c["updated_at"] for c in cards)
    assert [(c["interrupt_owed"], c["owed"]) for c in cards] == [(0, 0), (1, 1), (0, 0)]


def test_deleting_and_rebuilding_the_index_gives_the_same_query_results(tmp_path):
    path = tmp_path / "state" / "index.sqlite"
    index = Index(path)
    build_vaults(tmp_path / "vaults", index)
    before = snapshot(index)  # maintained incrementally by the vault writes
    assert len(before[2]) == 3
    index.close()

    path.unlink()
    rebuilt = Index(path)
    plans = {name: plan_dirs(tmp_path / "vaults" / name) for name in ("alpha", "beta")}
    rebuilt.rebuild(plans)
    assert snapshot(rebuilt) == before
    rebuilt.rebuild(plans)  # idempotent
    assert snapshot(rebuilt) == before


def test_removed_plan_directory_is_dropped_on_refresh(tmp_path):
    index = Index(tmp_path / "index.sqlite")
    plan = PlanVault.at(tmp_path / "p", 1, "x", "p", index)
    plan.create()
    assert len(index.plans("p")) == 1
    plan.spec_path.unlink()
    plan.path.rmdir()
    index.refresh_plan("p", plan.path)
    assert index.plans("p") == [] and index.projects() == ["p"]


def test_default_index_location_is_a_per_user_state_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    path = default_index_path(tmp_path / "root")
    assert path.parent == tmp_path / "state" / "omnimaestro"
    assert path.name.startswith("index-") and path.suffix == ".sqlite"
    assert default_index_path(tmp_path / "root") == path != default_index_path(tmp_path / "other-root")
    monkeypatch.delenv("XDG_STATE_HOME")
    assert default_index_path(tmp_path / "root").parent == Path.home() / ".local" / "state" / "omnimaestro"
