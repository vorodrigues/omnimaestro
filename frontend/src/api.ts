// Client of the Omnimaestro HTTP API (omnimaestro/api.py).

export type Column = "specification" | "planning" | "backlog" | "executing" | "reviewing" | "done";
export type DocStatus = "under_development" | "under_review" | "approved";

// The attempt shown to the user, 1 to MAX_ITERATIONS: the recorded `iteration` counts the cycles already run (0-based).
export const MAX_ITERATIONS = 3;
export const attempt = (iteration = 0) => Math.min(iteration + 1, MAX_ITERATIONS);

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
  revision?: number | null; // a SPEC/PLAN's revision; the revision whose PLAN created a card
  retry_to?: "executing" | "reviewing"; // blocked cards only (absent from an older engine)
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
  pr_url: string | null; // the PR of the latest record
  pr_state: PrState | null; // null until the PR is opened; `open` while a revision is in progress
  pr_refusal: MergeRefusal | null; // the last refused Merge, while `refused`
  merge_blocked: string | null; // why Merge (and the revision action, when shown) is unavailable
  revise: boolean; // Merge and the revision action shown: open or refused, no revision in progress
  revision: number; // the latest revision
  revisions: { revision: number; spec: Item; plan: Item | null }[]; // oldest first
  active: boolean;
  items: Item[];
};

export type PrState = "open" | "refused" | "merged" | "closed";

export type MergeRefusal = {
  reason: string;
  kind: "conflict" | "checks" | "review" | "protection";
  message: string; // GitHub's answer
  checks: { name: string; link: string | null; log: string | null }[]; // failed checks, the last 50 lines of their log
  comments: { author: string; body: string }[]; // comments and reviews
  feedback: string; // all of the above, as text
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

export const mergePlan = (project: string, number: number) =>
  post<{ state: PrState; refusal: MergeRefusal | null }>(`/api/projects/${encodeURIComponent(project)}/plans/${number}/merge`, {});

// The revision modal's PR feedback: the last refusal's, then the PR's current comments; `comments_error` when GitHub could not be read.
export const fetchPrFeedback = (project: string, number: number) =>
  request<{ feedback: string; comments_error: string | null }>(`/api/projects/${encodeURIComponent(project)}/plans/${number}/pr-feedback`);

export const revisePlan = (project: string, number: number, feedback: string, instructions: string) =>
  post<{ revision: number }>(`/api/projects/${encodeURIComponent(project)}/plans/${number}/revise`, { feedback, instructions });

export const createPlan = (project: string, title: string, description: string) =>
  post<PlanView>(`/api/projects/${encodeURIComponent(project)}/plans`, { title, description });

// --- Card detail (the modal): `GET C`, its actions, chat and terminal (C = cardPath) ---

type Selection = { project: string; plan: number; card: string; revision?: number };

export type AskedQuestion = {
  question: string;
  header?: string;
  multiSelect?: boolean;
  options?: { label: string; description?: string }[];
};

// A pending agent question: the Omnigent elicitation as received (AskUserQuestion, or a tool approval without questions).
export type Question = {
  session_id: string;
  elicitation_id: string;
  params: { message?: string; ask_user_question?: { questions?: AskedQuestion[] } } & Record<string, unknown>;
};

export type Detail = Omit<Item, "questions"> & {
  questions: Question[];
  held_answers: { elicitation_id: string; question: string; answered_at: string }[];
  role: string;
  description: string | null;
  session_ids: string[];
  // SPEC / PLAN
  body?: string;
  // Phase cards
  depends_on?: string[];
  branch?: string | null;
  references?: string;
  tasks?: { id: string; text: string; done: boolean }[];
  criteria?: { id: string; text: string; result: "passed" | "failed" | null; evidence: string | null }[];
  log?: { iteration: number; kind: string; text: string; verdict: string | null }[];
};

// An Omnigent session item (GET /v1/sessions/{id}/items).
export type ChatItem = {
  id: string;
  type: string; // message | function_call | function_call_output | reasoning | error ...
  role?: string;
  content?: { type: string; text?: string }[] | string;
  name?: string;
  arguments?: string;
  message?: string;
  code?: string;
};

export const cardPath = ({ project, plan, card }: Selection) =>
  `/api/projects/${encodeURIComponent(project)}/plans/${plan}/cards/${encodeURIComponent(card)}`;

// A SPEC/PLAN of a given revision (default: the latest).
export const revisionQuery = (s: Selection) => (s.revision ? `?revision=${s.revision}` : "");

export const fetchCard = (s: Selection) => request<Detail>(`${cardPath(s)}${revisionQuery(s)}`);

export const approve = (s: Selection, expected_updated_at: string, edits: string | null) =>
  post<Detail>(`${cardPath(s)}/approve`, { expected_updated_at, edits });

export const regenerate = (s: Selection, expected_updated_at: string, edits: string | null, instructions: string) =>
  post<Detail>(`${cardPath(s)}/regenerate`, { expected_updated_at, edits, instructions });

// Revision 1: the whole Plan; a revision r >= 2: only that revision.
export const rejectPlan = (s: Selection, revision?: number) =>
  post<unknown>(`/api/projects/${encodeURIComponent(s.project)}/plans/${s.plan}/reject`, revision ? { revision } : {});

export const answer = (s: Selection, elicitation_id: string, action: "accept" | "decline", content: Record<string, string | string[]> | null) =>
  post<Detail>(`${cardPath(s)}/answer`, { elicitation_id, action, content });

export const retry = (s: Selection, instructions: string) => post<Detail>(`${cardPath(s)}/retry`, { instructions: instructions.trim() || null });

export const sendChat = (s: Selection, text: string) => post<{ session_id: string }>(`${cardPath(s)}/chat${revisionQuery(s)}`, { text });

export const fetchChat = (s: Selection) => request<{ session_id: string; items: ChatItem[] }>(`${cardPath(s)}/chat${revisionQuery(s)}`);
