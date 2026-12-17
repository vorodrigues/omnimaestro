// Client of the Omnimaestro HTTP API (omnimaestro/api.py).

export type Column = "specification" | "planning" | "backlog" | "executing" | "reviewing" | "done";
export type DocStatus = "under_development" | "under_review" | "approved";

export type Item = {
  id: string; // SPEC | PLAN | CARD-kk
  kind: "spec" | "plan" | "card";
  title: string;
  column: Column;
  status: DocStatus | null; // SPEC and PLAN only
  attention: "none" | "question" | "blocked";
  highlight: boolean;
  questions: unknown[];
  awaiting_slot: boolean;
  blocked_reason: string | null;
  alerts: string[];
  iteration?: number;
  updated_at: string;
  active: boolean;
  session_id: string | null;
  omnigent_url: string | null;
  link: string; // /?project=&plan=&card=
};

export type PlanView = {
  project: string;
  number: number;
  id: string; // PLAN-nnn
  title: string | null;
  stage: string;
  pull_request: string | null;
  active: boolean;
  items: Item[];
};

export type ProjectRow = { name: string; active: boolean; plans: PlanView[] };

export type Board = {
  window: string;
  now: string;
  agents: { in_use: number | null; max: number };
  projects: ProjectRow[];
  errors: { path: string; error: string }[];
};

export type Filters = {
  activeProjects: boolean;
  project: string;
  activePlans: boolean;
  plan: string;
  activeCards: boolean;
  windowCount: number;
  windowUnit: "h" | "d";
};

export const DEFAULT_FILTERS: Filters = {
  activeProjects: true, project: "", activePlans: true, plan: "", activeCards: true, windowCount: 1, windowUnit: "d",
};

export class ApiError extends Error {}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(path, init);
  const body = await response.json().catch(() => null);
  if (!response.ok) {
    const detail = body?.detail;
    // FastAPI validation errors come as a list of {loc, msg}.
    const message = Array.isArray(detail) ? detail.map((d) => d.msg).join("; ") : detail;
    throw new ApiError(message || `${response.status} ${response.statusText}`);
  }
  return body as T;
}

const post = <T>(path: string, body: unknown) =>
  request<T>(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });

export function fetchBoard(filters: Filters): Promise<Board> {
  const params = new URLSearchParams({
    window: `${filters.windowCount}${filters.windowUnit}`,
    active_projects: String(filters.activeProjects),
    active_plans: String(filters.activePlans),
    active_cards: String(filters.activeCards),
  });
  if (filters.project.trim()) params.set("project", filters.project.trim());
  if (filters.plan.trim()) params.set("plan", filters.plan.trim());
  return request<Board>(`/api/board?${params}`);
}

export const fetchProjects = () => request<{ name: string }[]>("/api/projects");

export const createProject = (name: string, remote: string, mode: "create" | "clone") =>
  post<{ name: string }>("/api/projects", { name, remote, mode });

export const createPlan = (project: string, title: string, description: string) =>
  post<PlanView>(`/api/projects/${encodeURIComponent(project)}/plans`, { title, description });
