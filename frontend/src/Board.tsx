import { type ReactNode, useLayoutEffect, useRef, useState } from "react";
import { attempt, type Board as BoardData, type Column, type DocStatus, type Filters, type Item, mergePlan, type PlanView, type ProjectRow } from "./api";
import { PlanForm, ProjectForm, RevisionForm } from "./Forms";

export type Selection = { project: string; plan: number; card: string; revision?: number }; // revision: of a SPEC/PLAN

const COLUMNS: [Column, string][] = [
  ["specification", "Specification"],
  ["planning", "Planning"],
  ["backlog", "Backlog"],
  ["executing", "Executing"],
  ["reviewing", "Reviewing"],
  ["done", "Done"],
];

const STATUS: Record<DocStatus, [icon: string, label: string]> = {
  under_development: ["◐", "In development"],
  under_review: ["◉", "Under review"],
  approved: ["✓", "Approved"],
};

// A row's cells are as tall as the tallest of their first this many cards; beyond that a cell scrolls on its own.
const CELL_CARDS = 4;

// Manual expand/collapse choices, per Project (`project:<name>`) and per Plan (`plan:<name>/<number>`).
const EXPANSION_KEY = "omnimaestro.expanded";

// Initial state of a Plan row without a saved choice (SPEC-2, Linhas colapsáveis).
const startsExpanded = (plan: PlanView) =>
  plan.items.some((i) => ["backlog", "executing", "reviewing"].includes(i.column)
    || i.status === "under_development" || i.status === "under_review" || i.attention !== "none");

type Props = {
  board: BoardData;
  allProjects: string[];
  filters: Filters;
  selected: Selection | null;
  onSelect: (selection: Selection, link: string) => void;
  onChanged: () => void;
};

export default function Board({ board, allProjects, filters, selected, onSelect, onChanged }: Props) {
  // Projects the Active filter hides (a new one has no active card yet): listed apart so their `+` stays reachable.
  const shown = new Set(board.projects.map((p) => p.name));
  const name = filters.project.trim().toLowerCase();
  const hidden = allProjects.filter((p) => !shown.has(p) && p.toLowerCase().includes(name)).sort();
  const expansion = useExpansion();

  return (
    <div className="board-wrap">
      <div className="board" role="grid" aria-label="Kanban">
        <div className="board-head" role="row">
          <div className="head corner" role="columnheader">Project / Plan</div>
          {COLUMNS.map(([column, label]) => (
            <div key={column} className="head" role="columnheader">{label}</div>
          ))}
        </div>
        {board.projects.map((project) => (
          <ProjectBlock
            key={project.name} project={project} activeCards={filters.activeCards} expansion={expansion} selected={selected} onSelect={onSelect} onChanged={onChanged}
          />
        ))}
        {board.projects.length === 0 && <div className="board-foot muted">No Projects match the filters.</div>}
        <div className="board-foot">
          <AddProject onCreated={onChanged} />
        </div>
      </div>
      {hidden.length > 0 && (
        <section className="hidden-projects" aria-label="Projects hidden by the filters">
          <h2>Hidden by the Active filter</h2>
          {hidden.map((p) => (
            <div key={p} className="hidden-project">
              <span className="project-name">{p}</span>
              <AddPlan project={p} onCreated={onChanged} />
            </div>
          ))}
        </section>
      )}
    </div>
  );
}

type Expansion = ReturnType<typeof useExpansion>;

// A row is expanded by its saved choice or, without one, by the initial state fixed when the row first shows up
// (kept until a manual choice or a page load: state changes never expand or collapse a row).
function useExpansion() {
  const [saved, setSaved] = useState<Record<string, boolean>>(() => {
    try {
      return JSON.parse(localStorage.getItem(EXPANSION_KEY) ?? "{}");
    } catch {
      return {};
    }
  });
  const initial = useRef(new Map<string, boolean>());
  const isExpanded = (key: string, starts: () => boolean) => {
    if (key in saved) return saved[key];
    if (!initial.current.has(key)) initial.current.set(key, starts());
    return initial.current.get(key)!;
  };
  const choose = (key: string, expanded: boolean) => {
    const next = { ...saved, [key]: expanded };
    localStorage.setItem(EXPANSION_KEY, JSON.stringify(next));
    setSaved(next);
  };
  return { isExpanded, choose };
}

type BlockProps = {
  project: ProjectRow; activeCards: boolean; expansion: Expansion; selected: Selection | null; onSelect: Props["onSelect"]; onChanged: () => void;
};

// The Plan's cards with one SPEC and one PLAN card per revision, the latest first (SPEC-3 "UI"); the earlier
// revisions' documents follow the Active cards filter as the latest's do (filtered by the API).
function planCards(plan: PlanView, activeCards: boolean): Item[] {
  const earlier = (plan.revisions ?? []).filter((r) => r.revision !== plan.revision).reverse();
  const docs = (kind: Item["kind"]) => [
    ...plan.items.filter((i) => i.kind === kind),
    ...earlier.map((r) => (kind === "spec" ? r.spec : r.plan)).filter((i): i is Item => i !== null && (i.active || !activeCards)),
  ];
  return [...docs("spec"), ...docs("plan"), ...plan.items.filter((i) => i.kind === "card")];
}

function ProjectBlock({ project, activeCards, expansion, selected, onSelect, onChanged }: BlockProps) {
  const key = `project:${project.name}`;
  const expanded = expansion.isExpanded(key, () => project.plans.some(startsExpanded));
  const items = project.plans.flatMap((plan) => planCards(plan, activeCards));
  return (
    <section className="project-block" role="rowgroup" data-project={project.name} aria-label={project.name}>
      <div className="row-head project-head" role="rowheader" data-expanded={expanded}>
        <Toggle expanded={expanded} label={project.name} onClick={() => expansion.choose(key, !expanded)} />
        <div className="row-text">
          <span className="project-name">{project.name}</span>
          {!project.active && <span className="muted">no active cards</span>}
          {!expanded && <Highlights items={items} />}
        </div>
      </div>
      {expanded ? <div className="project-fill" /> : <Counts items={items} className="project-cell" />}
      {expanded && (
        <>
          {project.plans.map((plan) => (
            <PlanRow
              key={plan.number} plan={plan} activeCards={activeCards} expansion={expansion} selected={selected} onSelect={onSelect} onChanged={onChanged}
            />
          ))}
          {project.plans.length === 0 && <div className="wide-row muted"><span>No Plans match the filters.</span></div>}
          <div className="wide-row">
            <AddPlan project={project.name} onCreated={onChanged} />
          </div>
        </>
      )}
    </section>
  );
}

type PlanRowProps = {
  plan: PlanView; activeCards: boolean; expansion: Expansion; selected: Selection | null; onSelect: Props["onSelect"]; onChanged: () => void;
};

function PlanRow({ plan, activeCards, expansion, selected, onSelect, onChanged }: PlanRowProps) {
  const key = `plan:${plan.project}/${plan.number}`;
  const expanded = expansion.isExpanded(key, () => startsExpanded(plan));
  const items = planCards(plan, activeCards);
  const revised = (plan.revisions?.length ?? 1) > 1; // the SPEC/PLAN cards show their revision `r<r>`
  const cells = useRowHeight();
  return (
    <>
      <div className="row-head plan-head" role="rowheader" data-project={plan.project} data-plan={plan.number} data-expanded={expanded}>
        <Toggle expanded={expanded} label={plan.id} onClick={() => expansion.choose(key, !expanded)} />
        <div className="row-text">
          <PlanName plan={plan} />
          <span className="plan-title">{plan.title}</span>
          {expanded && plan.revise && <PlanActions plan={plan} onChanged={onChanged} />}
          {!expanded && <Highlights items={plan.items} />}
        </div>
      </div>
      {expanded ? COLUMNS.map(([column]) => {
        const cards = items.filter((item) => item.column === column);
        return (
          <Cell key={column} column={column} count={cards.length} cells={cells}>
            {cards.map((item) => {
              const revision = revised && item.kind !== "card" ? item.revision ?? undefined : undefined;
              const isSelected = selected?.project === plan.project && selected.plan === plan.number && selected.card === item.id
                && (item.kind === "card" || (selected.revision ?? plan.revision) === (item.revision ?? plan.revision));
              return (
                <CardTile
                  key={`${item.id}-${item.revision ?? ""}`} item={item} revision={revision} selected={isSelected}
                  onClick={() => onSelect(
                    { project: plan.project, plan: plan.number, card: item.id, ...(revision ? { revision } : {}) },
                    revision ? `${item.link}&revision=${revision}` : item.link,
                  )}
                />
              );
            })}
          </Cell>
        );
      }) : <Counts items={items} />}
    </>
  );
}

// `PLAN-<nnn>`, the link of its PR in a new tab once published, and the PR state's tag beside it (SPEC-3-1 "Linha do
// Plan"): `refused` in red, the last refusal's reason in its tooltip.
function PlanName({ plan }: { plan: PlanView }) {
  const state = plan.pr_state;
  const reason = state === "refused" ? plan.pr_refusal?.reason : undefined;
  return (
    <div className="plan-name">
      {plan.pr_url ? (
        <a className="plan-id" href={plan.pr_url} target="_blank" rel="noreferrer" title="Open the pull request in a new tab">
          {plan.id}
          <ExternalLink />
        </a>
      ) : (
        <span className="plan-id">{plan.id}</span>
      )}
      {state && (
        <span className={`badge pr-${state}`} data-pr-state={state} title={reason} aria-label={reason ? `${state}: ${reason}` : undefined}>{state}</span>
      )}
    </div>
  );
}

function ExternalLink() {
  return (
    <svg className="external" viewBox="0 0 24 24" width="12" height="12" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
      <path d="M15 3h6v6" />
      <path d="M10 14 21 3" />
      <path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6" />
    </svg>
  );
}

// `Merge` and the revision action of an open or refused PR (SPEC-3 Ação `Merge`, SPEC-3-1 "Ação de revision"), only in the
// expanded row and never while a revision is in progress. Merge is synchronous: its button shows the progress until
// GitHub's answer. Why both are disabled goes to their tooltip and accessible label; a failed call stays as text until
// the next action.
function PlanActions({ plan, onChanged }: { plan: PlanView; onChanged: () => void }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [revising, setRevising] = useState(false);
  const blocked = plan.merge_blocked;
  const refusal = plan.pr_state === "refused" ? plan.pr_refusal : null;
  const revision = refusal ? "Fix issues" : "Request changes";
  const merge = async () => {
    setBusy(true);
    setError(null);
    try {
      await mergePlan(plan.project, plan.number);
      onChanged();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };
  const revisionTip = blocked ?? refusal?.reason;
  return (
    <div className="plan-actions">
      <div className="pr-line">
        <button
          type="button" className="btn sm" disabled={busy || blocked !== null} aria-busy={busy}
          title={blocked ?? undefined} aria-label={blocked ? `Merge: ${blocked}` : undefined} onClick={merge}
        >
          {busy ? "Merging..." : "Merge"}
        </button>
        <button
          type="button" className={refusal ? "btn sm danger-outline" : "btn sm"} disabled={busy || blocked !== null}
          title={revisionTip} aria-label={revisionTip ? `${revision}: ${revisionTip}` : revision}
          onClick={() => {
            setError(null);
            setRevising(true);
          }}
        >
          {refusal ? revision : <><span className="label-long">Request changes</span><span className="label-short">Req. changes</span></>}
        </button>
      </div>
      {revising && <RevisionForm plan={plan} title={revision} onClose={() => setRevising(false)} onCreated={onChanged} />}
      {error && <div className="reason" role="alert">{error}</div>}
    </div>
  );
}

// SPEC-3 "Altura das células": every cell of a Plan row gets the height of the tallest of its cells' first CELL_CARDS cards
// (all of them when fewer; the cards vary in height). The cards scroll in a layer filling the whole cell. Refit on every
// render (content) and when a card's size changes (the column width, so the card wrapping): the cards are observed, not
// the cells this sets.
function useRowHeight() {
  const cells = useRef(new Set<HTMLDivElement>());
  useLayoutEffect(() => {
    const fit = () => {
      let height = 0;
      for (const cell of cells.current) {
        const scroll = cell.firstElementChild as HTMLElement;
        const last = scroll.children[Math.min(scroll.children.length, CELL_CARDS) - 1] as HTMLElement | undefined;
        if (!last) continue;
        const bottom = last.getBoundingClientRect().bottom - scroll.getBoundingClientRect().top + scroll.scrollTop; // unrounded
        height = Math.max(height, Math.ceil(cell.clientTop + bottom + parseFloat(getComputedStyle(scroll).paddingBottom)));
      }
      for (const cell of cells.current) cell.style.minHeight = height ? `${height}px` : "";
    };
    fit();
    const observer = new ResizeObserver(fit);
    for (const cell of cells.current) for (const card of cell.firstElementChild!.children) observer.observe(card);
    return () => observer.disconnect();
  });
  return cells.current;
}

function Cell({ column, count, cells, children }: { column: Column; count: number; cells: Set<HTMLDivElement>; children: ReactNode }) {
  const ref = (cell: HTMLDivElement | null) => {
    if (!cell) return;
    cells.add(cell);
    return () => {
      cells.delete(cell);
    };
  };
  return (
    <div ref={ref} className={count > CELL_CARDS ? "cell scrolls" : "cell"} role="gridcell" data-column={column}>
      <div className="cell-cards">{children}</div>
    </div>
  );
}

// Collapsed row summary: the number of cards in each column (SPEC and PLAN cards count).
function Counts({ items, className = "" }: { items: Item[]; className?: string }) {
  return COLUMNS.map(([column]) => {
    const count = items.filter((item) => item.column === column).length;
    return (
      <div key={column} className={`cell summary ${className}`} role="gridcell" data-column={column} data-count={count}>
        <span className={count ? "count" : "count zero"}>{count}</span>
      </div>
    );
  });
}

// Collapsed row summary: one badge per kind of highlight present.
function Highlights({ items }: { items: Item[] }) {
  const question = items.some((i) => i.attention === "question");
  const blocked = items.some((i) => i.attention === "blocked");
  const review = items.some((i) => i.status === "under_review");
  return (
    <div className="chips">
      {question && <span className="badge question">Question</span>}
      {blocked && <span className="badge blocked">Blocked</span>}
      {review && <span className="badge review" title="A SPEC or PLAN waits for approval">Approval pending</span>}
    </div>
  );
}

function Toggle({ expanded, label, onClick }: { expanded: boolean; label: string; onClick: () => void }) {
  return (
    <button type="button" className="btn ghost toggle" aria-expanded={expanded} aria-label={`${expanded ? "Collapse" : "Expand"} ${label}`} onClick={onClick}>
      {expanded ? "▾" : "▸"}
    </button>
  );
}

function CardTile({ item, revision, selected, onClick }: { item: Item; revision?: number; selected: boolean; onClick: () => void }) {
  const status = item.status ? STATUS[item.status] : null;
  const classes = ["card", item.kind, item.highlight && "highlight", selected && "selected"].filter(Boolean).join(" ");
  return (
    <a
      className={classes} href={item.link} data-card={item.id}
      onClick={(e) => {
        e.preventDefault();
        onClick();
      }}
    >
      <div className="card-top">
        <span className="card-id">{item.id}</span>
        {revision && <span className="badge revision" data-revision={revision}>r{revision}</span>}
        {status && (
          <span className={`status ${item.status}`} title={status[1]} aria-label={status[1]}>
            {status[0]} {status[1]}
          </span>
        )}
      </div>
      {item.kind === "card" && <div className="card-title">{item.title}</div>}
      <div className="chips">
        {item.attention === "question" && <span className="badge question">Question</span>}
        {item.attention === "blocked" && (
          <span className="badge blocked" title={item.blocked_reason ?? undefined}>Blocked</span>
        )}
        {item.awaiting_slot && <span className="badge waiting">Waiting for a slot</span>}
        {item.kind === "card" && ["executing", "reviewing", "done"].includes(item.column) && <span className="badge">Iteration {attempt(item.iteration)}</span>}
        {item.alerts.length > 0 && (
          <span className="badge alert" title={item.alerts.join("\n")}>Alert</span>
        )}
      </div>
    </a>
  );
}

function AddPlan({ project, onCreated }: { project: string; onCreated: () => void }) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <button type="button" className="btn ghost" onClick={() => setOpen(true)} aria-label={`New Plan in ${project}`}>
        + Plan
      </button>
      {open && <PlanForm project={project} onClose={() => setOpen(false)} onCreated={onCreated} />}
    </>
  );
}

function AddProject({ onCreated }: { onCreated: () => void }) {
  const [open, setOpen] = useState(false);
  if (!open) {
    return (
      <button type="button" className="btn ghost" onClick={() => setOpen(true)} aria-label="New Project">
        + Project
      </button>
    );
  }
  return <ProjectForm onClose={() => setOpen(false)} onCreated={onCreated} />;
}
