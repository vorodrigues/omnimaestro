import { useState } from "react";
import type { Filters } from "./api";

type Props = { filters: Filters; onChange: (filters: Filters) => void };

// What the API accepts (omnimaestro/api.py): a Plan number `2`, `002` or `PLAN-002`; a window count >= 1.
const validPlan = (text: string) => !text.trim() || /^\s*(PLAN-)?\d+\s*$/i.test(text);
const validCount = (text: string) => /^\d+$/.test(text) && Number(text) >= 1;

function Active({ name, checked, onChange }: { name: string; checked: boolean; onChange: (checked: boolean) => void }) {
  return (
    <label className="check">
      <input type="checkbox" name={name} checked={checked} onChange={(e) => onChange(e.target.checked)} /> Active
    </label>
  );
}

export default function FilterBar({ filters, onChange }: Props) {
  const set = (patch: Partial<Filters>) => onChange({ ...filters, ...patch });
  // Typed values are applied only once valid, so a half-typed one never reaches the board query.
  const [plan, setPlan] = useState(filters.plan);
  const [count, setCount] = useState(String(filters.windowCount));

  return (
    <form className="filters" onSubmit={(e) => e.preventDefault()} aria-label="Board filters">
      <div className="filter" role="group" aria-label="Projects">
        <span className="filter-label">Projects</span>
        <Active name="active_projects" checked={filters.activeProjects} onChange={(v) => set({ activeProjects: v })} />
        <input type="search" name="project" autoComplete="off" className="input" placeholder="Name" aria-label="Project name" value={filters.project} onChange={(e) => set({ project: e.target.value })} />
      </div>
      <div className="filter" role="group" aria-label="Plans">
        <span className="filter-label">Plans</span>
        <Active name="active_plans" checked={filters.activePlans} onChange={(v) => set({ activePlans: v })} />
        <input
          type="search" name="plan" autoComplete="off" className="input narrow" placeholder="Number" aria-label="Plan number" title="2, 002 or PLAN-002"
          aria-invalid={!validPlan(plan)} value={plan}
          onChange={(e) => {
            setPlan(e.target.value);
            if (validPlan(e.target.value)) set({ plan: e.target.value });
          }}
        />
      </div>
      <div className="filter" role="group" aria-label="Cards">
        <span className="filter-label">Cards</span>
        <Active name="active_cards" checked={filters.activeCards} onChange={(v) => set({ activeCards: v })} />
      </div>
      <div className="filter" role="group" aria-label="Active window">
        <span className="filter-label">Active window</span>
        <input
          type="number" name="window" autoComplete="off" min={1} className="input narrow" aria-label="Active window length" aria-invalid={!validCount(count)} value={count}
          onChange={(e) => {
            setCount(e.target.value);
            if (validCount(e.target.value)) set({ windowCount: Number(e.target.value) });
          }}
        />
        <select name="window_unit" autoComplete="off" className="input" aria-label="Active window unit" value={filters.windowUnit} onChange={(e) => set({ windowUnit: e.target.value as Filters["windowUnit"] })}>
          <option value="h">hours</option>
          <option value="d">days</option>
        </select>
      </div>
    </form>
  );
}
