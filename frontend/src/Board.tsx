import { Fragment, useState } from "react";
import { type Board as BoardData, type Column, type DocStatus, type Filters, type Item, type PlanView } from "./api";
import { PlanForm, ProjectForm } from "./Forms";

export type Selection = { project: string; plan: number; card: string };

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

  return (
    <div className="board-wrap">
      <div className="board" role="grid" aria-label="Kanban">
        <div className="head corner" role="columnheader">Project / Plan</div>
        {COLUMNS.map(([column, label]) => (
          <div key={column} className="head" role="columnheader">{label}</div>
        ))}
        {board.projects.map((project) => (
          <Fragment key={project.name}>
            <div className="project-row" role="rowheader" data-project={project.name}>
              <span className="project-name">{project.name}</span>
              {!project.active && <span className="muted">no active cards</span>}
            </div>
            {project.plans.map((plan) => (
              <PlanRow key={plan.number} plan={plan} selected={selected} onSelect={onSelect} />
            ))}
            {project.plans.length === 0 && <div className="empty-row muted">No Plans match the filters.</div>}
            <div className="add-row">
              <AddPlan project={project.name} onCreated={onChanged} />
            </div>
          </Fragment>
        ))}
        {board.projects.length === 0 && <div className="empty-row muted">No Projects match the filters.</div>}
        <div className="add-row last">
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

function PlanRow({ plan, selected, onSelect }: { plan: PlanView; selected: Selection | null; onSelect: Props["onSelect"] }) {
  return (
    <>
      <div className="plan-head" role="rowheader" data-project={plan.project} data-plan={plan.number}>
        <span className="plan-id">{plan.id}</span>
        <span className="plan-title">{plan.title}</span>
        {plan.pull_request && (
          <a href={plan.pull_request} target="_blank" rel="noreferrer">Pull request</a>
        )}
      </div>
      {COLUMNS.map(([column]) => (
        <div key={column} className="cell" role="gridcell" data-column={column}>
          {plan.items
            .filter((item) => item.column === column)
            .map((item) => (
              <CardTile
                key={item.id} item={item}
                selected={selected?.project === plan.project && selected.plan === plan.number && selected.card === item.id}
                onClick={() => onSelect({ project: plan.project, plan: plan.number, card: item.id }, item.link)}
              />
            ))}
        </div>
      ))}
    </>
  );
}

function CardTile({ item, selected, onClick }: { item: Item; selected: boolean; onClick: () => void }) {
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
        {!!item.iteration && <span className="badge">Iteration {item.iteration}</span>}
        {item.alerts.length > 0 && (
          <span className="badge alert" title={item.alerts.join("\n")}>Alert</span>
        )}
      </div>
      {item.attention === "blocked" && item.blocked_reason && <div className="reason">{item.blocked_reason}</div>}
    </a>
  );
}

function AddPlan({ project, onCreated }: { project: string; onCreated: () => void }) {
  const [open, setOpen] = useState(false);
  if (!open) {
    return (
      <button type="button" className="btn ghost" onClick={() => setOpen(true)} aria-label={`New Plan in ${project}`}>
        + Plan
      </button>
    );
  }
  return <PlanForm project={project} onClose={() => setOpen(false)} onCreated={onCreated} />;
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
