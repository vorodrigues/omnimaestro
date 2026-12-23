import { type FormEvent, useEffect, useState } from "react";
import { createPortal } from "react-dom";
import { createPlan, createProject, type PlanView, proposeFix } from "./api";

type FormProps = { onClose: () => void; onCreated: () => void };

// Runs a create call: errors stay in the form, success closes it and refreshes the board.
function useSubmit({ onClose, onCreated }: FormProps) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const submit = async (check: () => string | null, call: () => Promise<unknown>) => {
    const problem = check();
    setError(problem);
    if (problem) return;
    setBusy(true);
    try {
      await call();
      onClose();
      onCreated();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };
  return { busy, error, submit };
}

// The `+ Plan` modal (SPEC-2 "Criação de Plan"), in the card detail modal's dialog pattern; Cancel or `Esc` creates nothing.
export function PlanForm({ project, ...props }: FormProps & { project: string }) {
  const [title, setTitle] = useState("");
  const [description, setDescription] = useState("");
  const { busy, error, submit } = useSubmit(props);
  const close = busy ? () => {} : props.onClose; // a create in flight finishes first
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && close();
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [close]);
  const onSubmit = (e: FormEvent) => {
    e.preventDefault();
    submit(
      () => (!title.trim() ? "A title is required." : !description.trim() ? "A description is required." : null),
      () => createPlan(project, title.trim(), description.trim()),
    );
  };
  return createPortal(
    <div className="dialog-overlay" onMouseDown={(e) => e.target === e.currentTarget && close()}>
      <form className="dialog plan-modal" role="dialog" aria-modal="true" aria-labelledby="plan-modal-title" onSubmit={onSubmit} noValidate>
        <div className="dialog-header">
          <h2 className="dialog-title" id="plan-modal-title">New Plan</h2>
          <div className="dialog-description">in {project}</div>
          <button type="button" className="btn ghost icon dialog-close" onClick={close} aria-label="Close">✕</button>
        </div>
        <label className="field">
          <span>Title</span>
          <input className="input" name="title" autoComplete="off" value={title} onChange={(e) => setTitle(e.target.value)} autoFocus />
        </label>
        <label className="field">
          <span>Initial description</span>
          <textarea className="input" name="description" autoComplete="off" rows={5} value={description} onChange={(e) => setDescription(e.target.value)} />
        </label>
        {error && <p className="form-error" role="alert">{error}</p>}
        <div className="dialog-footer">
          <button type="button" className="btn" onClick={close} disabled={busy}>Cancel</button>
          <button type="submit" className="btn primary" disabled={busy}>{busy ? "Creating..." : "Create Plan"}</button>
        </div>
      </form>
    </div>,
    document.body,
  );
}

// `Propose fix` (SPEC-3 "Criação por `Propose fix`"), in the `+ Plan` modal's pattern: the last refusal's PR feedback
// (editable) and optional instructions, at least one of them; creates the next revision of the Plan.
export function ProposeFixForm({ plan, feedback: refusal, ...props }: FormProps & { plan: PlanView; feedback: string }) {
  const [feedback, setFeedback] = useState(refusal);
  const [instructions, setInstructions] = useState("");
  const { busy, error, submit } = useSubmit(props);
  const close = busy ? () => {} : props.onClose;
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && close();
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [close]);
  const onSubmit = (e: FormEvent) => {
    e.preventDefault();
    submit(
      () => (!feedback.trim() && !instructions.trim() ? "Enter the PR feedback or additional instructions." : null),
      () => proposeFix(plan.project, plan.number, feedback.trim(), instructions.trim()),
    );
  };
  return createPortal(
    <div className="dialog-overlay" onMouseDown={(e) => e.target === e.currentTarget && close()}>
      <form className="dialog plan-modal fix-modal" role="dialog" aria-modal="true" aria-labelledby="fix-modal-title" onSubmit={onSubmit} noValidate>
        <div className="dialog-header">
          <h2 className="dialog-title" id="fix-modal-title">Propose fix</h2>
          <div className="dialog-description">{plan.project} · {plan.id} · revision {plan.revision + 1}</div>
          <button type="button" className="btn ghost icon dialog-close" onClick={close} aria-label="Close">✕</button>
        </div>
        <label className="field">
          <span>PR feedback</span>
          <textarea className="input" name="feedback" autoComplete="off" rows={10} value={feedback} onChange={(e) => setFeedback(e.target.value)} autoFocus />
        </label>
        <label className="field">
          <span>Additional instructions (optional)</span>
          <textarea className="input" name="instructions" autoComplete="off" rows={3} value={instructions} onChange={(e) => setInstructions(e.target.value)} />
        </label>
        {error && <p className="form-error" role="alert">{error}</p>}
        <div className="dialog-footer">
          <button type="button" className="btn" onClick={close} disabled={busy}>Cancel</button>
          <button type="submit" className="btn primary" disabled={busy}>{busy ? "Creating..." : "Create revision"}</button>
        </div>
      </form>
    </div>,
    document.body,
  );
}

export function ProjectForm(props: FormProps) {
  const [name, setName] = useState("");
  const [remote, setRemote] = useState("");
  const [mode, setMode] = useState<"create" | "clone">("create");
  const { busy, error, submit } = useSubmit(props);
  const onSubmit = (e: FormEvent) => {
    e.preventDefault();
    submit(
      () => (!name.trim() ? "A name is required." : !remote.trim() ? "A remote is required." : null),
      () => createProject(name.trim(), remote.trim(), mode),
    );
  };
  return (
    <form className="create-form" onSubmit={onSubmit} aria-label="New Project">
      <h3>New Project</h3>
      <label className="field">
        <span>Name</span>
        <input className="input" name="name" autoComplete="off" value={name} onChange={(e) => setName(e.target.value)} autoFocus />
      </label>
      <label className="field">
        <span>Remote</span>
        <input className="input" name="remote" autoComplete="url" value={remote} onChange={(e) => setRemote(e.target.value)} placeholder="git@github.com:owner/repo.git" />
      </label>
      <div className="modes" role="radiogroup" aria-label="How to create the Project">
        <label className="check">
          <input type="radio" name="mode" checked={mode === "create"} onChange={() => setMode("create")} /> Create
          <span className="muted"> (git init + this remote; the remote must be empty)</span>
        </label>
        <label className="check">
          <input type="radio" name="mode" checked={mode === "clone"} onChange={() => setMode("clone")} /> Clone
          <span className="muted"> (from this URL)</span>
        </label>
      </div>
      {error && <p className="form-error" role="alert">{error}</p>}
      <div className="actions">
        <button type="submit" className="btn primary" disabled={busy}>{busy ? "Creating..." : "Create Project"}</button>
        <button type="button" className="btn" onClick={props.onClose} disabled={busy}>Cancel</button>
      </div>
    </form>
  );
}
