import { type FormEvent, useState } from "react";
import { createPlan, createProject } from "./api";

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

export function PlanForm({ project, ...props }: FormProps & { project: string }) {
  const [title, setTitle] = useState("");
  const [description, setDescription] = useState("");
  const { busy, error, submit } = useSubmit(props);
  const onSubmit = (e: FormEvent) => {
    e.preventDefault();
    submit(
      () => (!title.trim() ? "A title is required." : !description.trim() ? "A description is required." : null),
      () => createPlan(project, title.trim(), description.trim()),
    );
  };
  return (
    <form className="create-form" onSubmit={onSubmit} aria-label={`New Plan in ${project}`}>
      <h3>New Plan in {project}</h3>
      <label className="field">
        <span>Title</span>
        <input className="input" name="title" autoComplete="off" value={title} onChange={(e) => setTitle(e.target.value)} autoFocus />
      </label>
      <label className="field">
        <span>Initial description</span>
        <textarea className="input" name="description" autoComplete="off" rows={4} value={description} onChange={(e) => setDescription(e.target.value)} />
      </label>
      {error && <p className="form-error" role="alert">{error}</p>}
      <div className="actions">
        <button type="submit" className="btn primary" disabled={busy}>{busy ? "Creating..." : "Create Plan"}</button>
        <button type="button" className="btn" onClick={props.onClose} disabled={busy}>Cancel</button>
      </div>
    </form>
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
