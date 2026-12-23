import { type Dispatch, type ReactNode, type SetStateAction, Suspense, lazy, useCallback, useEffect, useRef, useState } from "react";
import {
  type AskedQuestion, MAX_ITERATIONS, type Detail, type Question, answer, attempt, approve, fetchCard, regenerate, rejectPlan, retry,
} from "./api";
import type { Selection } from "./Board";
import ChatTab from "./ChatTab";
const TerminalTab = lazy(() => import("./TerminalTab")); // xterm.js, loaded on first use

// The card detail modal (SPEC-1 "Modal de detalhe do card"): Details, Chat, Terminal and Omnigent tabs, opened on Details.
type Tab = "details" | "chat" | "terminal" | "omnigent";
const TABS: [Tab, string][] = [["details", "Details"], ["chat", "Chat"], ["terminal", "Terminal"], ["omnigent", "Omnigent"]];

// A warning before an action: with `onConfirm`, Cancel / Continue; without, only an acknowledgement (nothing is sent).
type Confirm = { title: string; message: string; confirmLabel?: string; destructive?: boolean; onConfirm?: () => void };

type Props = {
  selection: Selection;
  tick: number; // bumped on every event of the card's Plan: the detail is read again
  onClose: () => void;
  onChanged: () => void;
};

const COLUMN_LABEL: Record<string, string> = {
  specification: "Specification", planning: "Planning", backlog: "Backlog", executing: "Executing", reviewing: "Reviewing", done: "Done",
};
const STATUS_LABEL: Record<string, string> = { under_development: "In development", under_review: "Under review", approved: "Approved" };

export default function CardModal({ selection, tick, onClose, onChanged }: Props) {
  const [tab, setTab] = useState<Tab>("details");
  const [detail, setDetail] = useState<Detail | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [confirm, setConfirm] = useState<Confirm | null>(null);
  const [drafts, setDrafts] = useState<Drafts>({}); // the answers being written, shared by the Details and Chat tabs
  const latest = useRef(0);

  const load = useCallback(async () => {
    const call = ++latest.current;
    try {
      const data = await fetchCard(selection);
      if (call === latest.current) {
        setDetail(data);
        setError(null);
      }
    } catch (e) {
      if (call === latest.current) setError((e as Error).message);
    }
  }, [selection]);

  useEffect(() => {
    load();
  }, [load, tick]);

  // An action's response is the card as it is now; a newer read never loses to it.
  const update = (data: Detail) => {
    latest.current++;
    setDetail(data);
    setError(null);
    onChanged();
  };

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      if (confirm) setConfirm(null);
      else onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [confirm, onClose]);

  const planId = `PLAN-${String(selection.plan).padStart(3, "0")}`;
  return (
    <div className="dialog-overlay" onMouseDown={(e) => e.target === e.currentTarget && onClose()}>
      <div className="dialog card-modal" role="dialog" aria-modal="true" aria-labelledby="card-modal-title" data-card={selection.card}>
        <div className="dialog-header">
          <h2 className="dialog-title" id="card-modal-title">
            <span className="card-id">{selection.card}</span>
            {selection.revision && <span className="badge revision" data-revision={selection.revision}>r{selection.revision}</span>}
            {" "}{detail?.kind === "card" ? detail.title : ""}
          </h2>
          <div className="dialog-description">
            {selection.project} · {planId}
            {detail && <> · {COLUMN_LABEL[detail.column]}</>}
            {detail?.status && <span className={`status ${detail.status}`}> · {STATUS_LABEL[detail.status]}</span>}
            {detail?.attention === "question" && <span className="badge question">Question</span>}
            {detail?.attention === "blocked" && <span className="badge blocked">Blocked</span>}
            {detail?.awaiting_slot && <span className="badge waiting">Waiting for a slot</span>}
          </div>
          <button type="button" className="btn ghost icon dialog-close" onClick={onClose} aria-label="Close">✕</button>
        </div>
        <div className="tabs-list" role="tablist">
          {TABS.map(([id, label]) => (
            <button
              key={id} type="button" role="tab" id={`tab-${id}`} aria-selected={tab === id} aria-controls={`panel-${id}`}
              className="tabs-trigger" data-active={tab === id || undefined} onClick={() => setTab(id)}
            >
              {label}
            </button>
          ))}
        </div>
        <div className="tab-panel" role="tabpanel" id={`panel-${tab}`} aria-labelledby={`tab-${tab}`} data-tab={tab}>
          {error && <div className="alert destructive" role="alert">{error}</div>}
          {detail === null ? (
            !error && <p className="muted">Loading...</p>
          ) : tab === "details" ? (
            detail.kind === "card" ? (
              <CardDetails s={selection} detail={detail} onUpdate={update} drafts={[drafts, setDrafts]} />
            ) : (
              <DocumentDetails s={selection} detail={detail} onUpdate={update} onRejected={onClose} setConfirm={setConfirm} drafts={[drafts, setDrafts]} />
            )
          ) : tab === "chat" ? (
            <SessionGate detail={detail}>
              <ChatTab
                key={detail.session_id} s={selection} footerKey={detail.questions[0]?.elicitation_id}
                footer={<PendingQuestion s={selection} detail={detail} onUpdate={update} drafts={[drafts, setDrafts]} />}
              />
            </SessionGate>
          ) : tab === "terminal" ? (
            <SessionGate detail={detail}>
              <Suspense fallback={<p className="muted">Loading the terminal...</p>}><TerminalTab key={detail.session_id} s={selection} /></Suspense>
            </SessionGate>
          ) : (
            <OmnigentTab detail={detail} />
          )}
        </div>
      </div>
      {confirm && <ConfirmDialog confirm={confirm} onClose={() => setConfirm(null)} />}
    </div>
  );
}

function SessionGate({ detail, children }: { detail: Detail; children: ReactNode }) {
  if (!detail.session_id) return <p className="muted empty-state">No agent session yet: it starts when the {detail.kind === "card" ? "card enters Executing" : "agent starts"}.</p>;
  return (
    <>
      <p className="muted session-line">
        Current session: the {detail.role} <code>{detail.session_id}</code>
      </p>
      {children}
    </>
  );
}

function OmnigentTab({ detail }: { detail: Detail }) {
  if (!detail.omnigent_url) return <p className="muted empty-state">No agent session yet.</p>;
  return (
    <div className="omnigent-tab">
      <p>
        The current session of this card is the {detail.role}'s <code>{detail.session_id}</code>.
      </p>
      <a className="btn primary" href={detail.omnigent_url} target="_blank" rel="noreferrer" data-testid="omnigent-link">
        Open the session in Omnigent ↗
      </a>
      <p className="muted"><code>{detail.omnigent_url}</code></p>
    </div>
  );
}

function ConfirmDialog({ confirm, onClose }: { confirm: Confirm; onClose: () => void }) {
  return (
    <div className="dialog-overlay nested" onMouseDown={(e) => e.target === e.currentTarget && onClose()}>
      <div className="dialog confirm" role="alertdialog" aria-modal="true" aria-labelledby="confirm-title" aria-describedby="confirm-message">
        <h2 className="dialog-title" id="confirm-title">{confirm.title}</h2>
        <p className="dialog-description" id="confirm-message">{confirm.message}</p>
        <div className="dialog-footer">
          {confirm.onConfirm ? (
            <>
              <button type="button" className="btn" onClick={onClose} autoFocus>Cancel</button>
              <button
                type="button" className={`btn ${confirm.destructive ? "destructive" : "primary"}`}
                onClick={() => {
                  onClose();
                  confirm.onConfirm!();
                }}
              >
                {confirm.confirmLabel ?? "Continue"}
              </button>
            </>
          ) : (
            <button type="button" className="btn primary" onClick={onClose} autoFocus>OK</button>
          )}
        </div>
      </div>
    </div>
  );
}

// Runs one action at a time; its refusal stays on screen.
function useAction() {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const run = async (call: () => Promise<void>) => {
    setBusy(true);
    setError(null);
    try {
      await call();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };
  return { busy, error, run };
}

// --- SPEC / PLAN --------------------------------------------------------------------

type DocProps = {
  s: Selection;
  detail: Detail;
  onUpdate: (d: Detail) => void;
  onRejected: () => void;
  setConfirm: (c: Confirm) => void;
  drafts: SharedDrafts;
};

function DocumentDetails({ s, detail, onUpdate, onRejected, setConfirm, drafts }: DocProps) {
  const reviewing = detail.status === "under_review";
  const blocked = detail.attention === "blocked"; // a PLAN whose planner never submitted: Regenerate resumes it
  const label = detail.id;
  // The version the user is looking at: edits are based on it, Approve and Regenerate send its `updated_at`.
  const [seen, setSeen] = useState({ version: detail.updated_at, body: detail.body ?? "" });
  const [text, setText] = useState(detail.body ?? "");
  const [instructions, setInstructions] = useState("");
  const { busy, error, run } = useAction();
  const dirty = text !== seen.body;
  const stale = detail.updated_at !== seen.version;

  useEffect(() => {
    if (stale && !dirty) {
      setSeen({ version: detail.updated_at, body: detail.body ?? "" });
      setText(detail.body ?? "");
    }
  }, [stale, dirty, detail.updated_at, detail.body]);

  const edits = dirty ? text : null;
  const done = (d: Detail) => {
    onUpdate(d);
    setSeen({ version: d.updated_at, body: d.body ?? "" });
    setText(d.body ?? "");
    setInstructions("");
  };
  const doApprove = () => run(async () => done(await approve(s, seen.version, edits)));
  const onApprove = () => {
    if (instructions.trim()) {
      setConfirm({
        title: "The instructions will be ignored",
        message: `Approve does not send instructions to the agent: they will be discarded and the ${label} approved${dirty ? " with your edits" : ""}.`,
        onConfirm: doApprove,
      });
    } else doApprove();
  };
  const onRegenerate = () => {
    if (!instructions.trim()) {
      setConfirm({ title: "Instructions are required", message: `Regenerate needs instructions for the agent. Nothing was sent.` });
      return;
    }
    run(async () => done(await regenerate(s, seen.version, edits, instructions.trim())));
  };
  // Revision 1 deletes the whole Plan; a revision r >= 2 discards only that revision (SPEC-3 "`Reject` de uma revision").
  const revision = detail.revision && detail.revision > 1 ? detail.revision : undefined;
  const onReject = () => setConfirm(revision ? {
    title: `Reject revision ${revision} of PLAN-${String(s.plan).padStart(3, "0")}?`,
    message: `Only revision ${revision} will be discarded: its SPEC and PLAN are removed (the removal is committed) and its Omnigent sessions archived. `
      + "The Plan, its earlier revisions, cards and pull request stay as they were.",
    confirmLabel: "Reject the revision",
    destructive: true,
    onConfirm: () => run(async () => {
      await rejectPlan(s, revision);
      onRejected();
    }),
  } : {
    title: `Reject PLAN-${String(s.plan).padStart(3, "0")}?`,
    message: "The whole Plan will be deleted: its vault folder, worktrees and local branches. Its Omnigent sessions are archived. This cannot be undone.",
    confirmLabel: "Reject the Plan",
    destructive: true,
    onConfirm: () => run(async () => {
      await rejectPlan(s);
      onRejected();
    }),
  });

  return (
    <div className="details">
      {blocked && (
        <div className="alert destructive" role="alert" data-alert="blocked">
          <div className="alert-title">The {label} is blocked</div>
          <div className="alert-description">{detail.blocked_reason ?? "No reason recorded."}</div>
          <div className="alert-description">Regenerate with instructions resumes the planner.</div>
        </div>
      )}
      <QuestionArea s={s} detail={detail} onUpdate={onUpdate} drafts={drafts} />
      {s.card === "SPEC" && detail.description && (
        <section>
          <h3>Initial description</h3>
          <p className="prose">{detail.description}</p>
        </section>
      )}
      <section>
        <h3>{label === "SPEC" ? "Specification" : "Plan"}</h3>
        {reviewing ? (
          <>
            {stale && dirty && (
              <div className="alert warning" role="alert">
                <div className="alert-description">
                  The {label} changed since you started editing: Approve and Regenerate will be refused.{" "}
                  <button type="button" className="btn sm" onClick={() => setText(seen.body)}>Discard my edits</button>
                </div>
              </div>
            )}
            <textarea
              className="input doc-editor" name="document" autoComplete="off" aria-label={`${label} document`} value={text} onChange={(e) => setText(e.target.value)}
              spellCheck={false}
            />
            {dirty && <p className="muted">Edited: your changes are saved with Approve or Regenerate.</p>}
          </>
        ) : detail.body ? (
          <pre className="doc" aria-label={`${label} document`}>{detail.body}</pre>
        ) : (
          <p className="muted">
            {label === "SPEC" ? "The specifier has not submitted the SPEC yet: talk to it in the Chat tab." : "The planner has not submitted the PLAN yet."}
          </p>
        )}
      </section>
      {(reviewing || blocked) && (
        <section className="review-actions">
          <label className="field">
            <span>Additional instructions</span>
            <textarea
              className="input" name="instructions" autoComplete="off" rows={3} value={instructions} onChange={(e) => setInstructions(e.target.value)}
              placeholder="Instructions for the agent (used by Regenerate)"
            />
          </label>
          {error && <p className="form-error" role="alert">{error}</p>}
          <div className="actions">
            {reviewing && <button type="button" className="btn primary" disabled={busy} onClick={onApprove}>Approve</button>}
            <button type="button" className="btn" disabled={busy} onClick={onRegenerate}>Regenerate</button>
            <button type="button" className="btn destructive" disabled={busy} onClick={onReject}>Reject</button>
          </div>
        </section>
      )}
    </div>
  );
}

// --- Phase cards --------------------------------------------------------------------

const RETRY_TO = {
  reviewing: "Retry reabre a revisão com um novo evaluator",
  executing: "Retry devolve o card ao generator (Executing)",
};

function CardDetails({ s, detail, onUpdate, drafts }: QuestionProps) {
  const [instructions, setInstructions] = useState("");
  const { busy, error, run } = useAction();
  const blocked = detail.attention === "blocked";
  const onRetry = () => run(async () => {
    onUpdate(await retry(s, instructions));
    setInstructions("");
  });
  return (
    <div className="details">
      {blocked && (
        <div className="alert destructive" role="alert" data-alert="blocked">
          <div className="alert-title">{detail.id} is blocked</div>
          <div className="alert-description">{detail.blocked_reason ?? "No reason recorded."}</div>
          <label className="field">
            <span>Instructions (optional)</span>
            <textarea className="input" name="retry-instructions" autoComplete="off" rows={2} value={instructions} onChange={(e) => setInstructions(e.target.value)} />
          </label>
          {error && <p className="form-error" role="alert">{error}</p>}
          <div className="actions">
            <button type="button" className="btn primary" disabled={busy} onClick={onRetry}>Retry</button>
            {detail.retry_to && <span className="muted retry-to" data-retry-to={detail.retry_to}>{RETRY_TO[detail.retry_to]}</span>}
          </div>
        </div>
      )}
      {detail.alerts.map((a) => (
        <div key={a} className="alert warning" role="status"><div className="alert-description">{a}</div></div>
      ))}
      <QuestionArea s={s} detail={detail} onUpdate={onUpdate} drafts={drafts} />
      <dl className="meta">
        <dt>Iteration</dt><dd>{attempt(detail.iteration)} of {MAX_ITERATIONS}</dd>
        <dt>Depends on</dt><dd>{detail.depends_on?.length ? detail.depends_on.join(", ") : "none"}</dd>
        {detail.branch && <><dt>Branch</dt><dd><code>{detail.branch}</code></dd></>}
      </dl>
      {detail.description && <p className="prose">{detail.description}</p>}
      <section>
        <h3>Tasks</h3>
        {!detail.tasks?.length && <p className="muted">No tasks.</p>}
        <ul className="checklist">
          {detail.tasks?.map((t) => (
            <li key={t.id} data-done={t.done || undefined}>
              <input type="checkbox" name={`task-${t.id}`} checked={t.done} readOnly disabled aria-label={t.done ? "Done" : "To do"} />
              <span><span className="item-id">{t.id}</span> {t.text}</span>
            </li>
          ))}
        </ul>
      </section>
      <section>
        <h3>Success Criteria</h3>
        {!detail.criteria?.length && <p className="muted">No criteria.</p>}
        <ul className="checklist criteria">
          {detail.criteria?.map((c) => (
            <li key={c.id} data-result={c.result ?? "pending"}>
              <span className={`badge result ${c.result ?? "pending"}`}>{c.result ?? "pending"}</span>
              <div>
                <div><span className="item-id">{c.id}</span> {c.text}</div>
                {c.evidence && <div className="evidence">{c.evidence}</div>}
              </div>
            </li>
          ))}
        </ul>
      </section>
      <section>
        <h3>Iteration log</h3>
        {detail.log?.length ? (
          <ol className="log">
            {detail.log.map((e, n) => (
              <li key={n} data-kind={e.kind}>
                <span className="badge">Iteration {attempt(e.iteration)}</span>
                <span className="log-kind">{e.kind}</span>
                {e.verdict && <span className={`badge result ${e.verdict === "approved" ? "passed" : "failed"}`}>{e.verdict}</span>}
                <div className="log-text">{e.text}</div>
              </li>
            ))}
          </ol>
        ) : (
          <p className="muted">No iterations yet.</p>
        )}
      </section>
      {detail.references && (
        <section>
          <h3>References</h3>
          <p className="prose muted">{detail.references}</p>
        </section>
      )}
    </div>
  );
}

// --- Questions ----------------------------------------------------------------------

// The draft answers of each pending question (by elicitation): the choices and the "Other" texts, per question text.
type Draft = { chosen: Record<string, string[]>; other: Record<string, string> };
type Drafts = Record<string, Draft>;
type SharedDrafts = [Drafts, Dispatch<SetStateAction<Drafts>>];
type QuestionProps = { s: Selection; detail: Detail; onUpdate: (d: Detail) => void; drafts: SharedDrafts };

function QuestionArea(props: QuestionProps) {
  const { detail } = props;
  return (
    <>
      <PendingQuestion {...props} />
      {detail.awaiting_slot && (
        <div className="alert info" role="status" data-alert="waiting">
          <div className="alert-title">Waiting for an agent slot</div>
          <div className="alert-description">
            {detail.held_answers.length
              ? "Your answer is recorded; it reaches the agent as soon as an agent slot is free."
              : "The card starts as soon as an agent slot is free."}
          </div>
          {detail.held_answers.map((a) => (
            <div key={a.elicitation_id} className="alert-description held">Answered: {a.question}</div>
          ))}
        </div>
      )}
    </>
  );
}

// The current pending question's alert and answer form: in the Details tab, and at the end of the Chat tab's history
// (SPEC-3 "Perguntas na aba chat"), on the same draft.
function PendingQuestion({ s, detail, onUpdate, drafts }: QuestionProps) {
  const [current, ...queued] = detail.questions;
  return current ? <QuestionAlert key={current.elicitation_id} s={s} question={current} queued={queued.length} onUpdate={onUpdate} drafts={drafts} /> : null;
}

// AskUserQuestion (SPEC-2 "Perguntas dos agentes"): several questions get one tab each plus a final "Submit" tab, the only
// place to send from; ←/→ switch tabs, except in a text field. A single question shows directly, with its own send button.
type AlertProps = { s: Selection; question: Question; queued: number; onUpdate: (d: Detail) => void; drafts: SharedDrafts };

function QuestionAlert({ s, question, queued, onUpdate, drafts: [drafts, setDrafts] }: AlertProps) {
  const asked = question.params.ask_user_question?.questions ?? [];
  const tabbed = asked.length > 1;
  const [tab, setTab] = useState(0); // asked.length is the Submit tab
  const id = question.elicitation_id;
  const { chosen, other } = drafts[id] ?? { chosen: {}, other: {} };
  const edit = <K extends keyof Draft>(part: K, change: (now: Draft[K]) => Draft[K]) =>
    setDrafts((all) => {
      const draft = all[id] ?? { chosen: {}, other: {} };
      return { ...all, [id]: { ...draft, [part]: change(draft[part]) } };
    });
  const setChosen = (change: (c: Draft["chosen"]) => Draft["chosen"]) => edit("chosen", change);
  const setOther = (change: (o: Draft["other"]) => Draft["other"]) => edit("other", change);
  const { busy, error, run } = useAction();

  const send = (action: "accept" | "decline", content: Record<string, string | string[]> | null) =>
    run(async () => onUpdate(await answer(s, question.elicitation_id, action, content)));

  // "Other" is an alternative to the options: it replaces the choice of a single-choice question and adds to a multiple one.
  const values = (q: AskedQuestion) => {
    const free = (other[q.question] ?? "").trim();
    const labels = chosen[q.question] ?? [];
    return q.multiSelect ? [...labels, ...(free ? [free] : [])] : free ? [free] : labels.slice(0, 1);
  };
  const complete = asked.every((q) => values(q).length > 0);
  const label = (q: AskedQuestion, n: number) => q.header || String(n + 1);

  const submit = () => {
    if (!complete || (tabbed && tab !== asked.length)) return;
    send("accept", Object.fromEntries(asked.map((q) => [q.question, q.multiSelect ? values(q) : values(q)[0]])));
  };

  const pick = (q: string, label: string, multi: boolean) => {
    setChosen((c) => {
      const now = c[q] ?? [];
      return { ...c, [q]: multi ? (now.includes(label) ? now.filter((l) => l !== label) : [...now, label]) : [label] };
    });
    if (!multi) setOther((o) => ({ ...o, [q]: "" }));
  };

  // On the window: a tab switch unmounts the focused option, so the focus may land outside the form.
  useEffect(() => {
    if (!tabbed) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
      const target = e.target as HTMLElement;
      if (target instanceof HTMLTextAreaElement || (target instanceof HTMLInputElement && !["radio", "checkbox"].includes(target.type))) return;
      e.preventDefault(); // radios would otherwise change the choice
      setTab((t) => Math.min(asked.length, Math.max(0, t + (e.key === "ArrowRight" ? 1 : -1))));
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [tabbed, asked.length]);

  const renderQuestion = (q: AskedQuestion, n: number) => (
    <fieldset key={q.question} className="asked">
      <legend>
        {q.header && !tabbed && <span className="badge">{q.header}</span>} {q.question}
      </legend>
      {q.options?.map((o) => (
        <label key={o.label} className="option" data-selected={(chosen[q.question] ?? []).includes(o.label) || undefined}>
          <input
            type={q.multiSelect ? "checkbox" : "radio"} name={`q${n}`} checked={(chosen[q.question] ?? []).includes(o.label)}
            onChange={() => pick(q.question, o.label, !!q.multiSelect)}
          />
          <span>
            <span className="option-label">{o.label}</span>
            {o.description && <span className="muted"> {o.description}</span>}
          </span>
        </label>
      ))}
      <input
        className="input" type="text" name={`q${n}-other`} autoComplete="off" aria-label={`Other answer: ${q.question}`} placeholder={q.options?.length ? "Other (free text)" : "Your answer"}
        value={other[q.question] ?? ""}
        onChange={(e) => {
          const value = e.target.value;
          setOther((o) => ({ ...o, [q.question]: value }));
          if (!q.multiSelect && value) setChosen((c) => ({ ...c, [q.question]: [] }));
        }}
      />
    </fieldset>
  );

  const sendButton = <button type="submit" className="btn primary" disabled={busy || !complete}>Send answer</button>;

  return (
    <div className="alert question" role="alert" data-alert="question">
      <div className="alert-title">The agent has a question{queued ? ` (${queued} more after this one)` : ""}</div>
      {question.params.message && <div className="alert-description">{question.params.message}</div>}
      {asked.length ? (
        <form
          className="answer-form" aria-label="Answer"
          onSubmit={(e) => {
            e.preventDefault();
            submit();
          }}
        >
          {tabbed ? (
            <>
              <div className="tabs-list question-tabs" role="tablist" aria-label="Questions">
                {[...asked.map((q, n) => [label(q, n), values(q).length > 0] as const), ["Submit", false] as const].map(([text, done], n) => (
                  <button
                    key={n} type="button" role="tab" id={`question-tab-${n}`} aria-selected={tab === n} aria-controls="question-panel"
                    className="tabs-trigger" data-active={tab === n || undefined} data-answered={done || undefined} onClick={() => setTab(n)}
                  >
                    {done && <span className="answered" aria-label="answered">✓ </span>}{text}
                  </button>
                ))}
              </div>
              <div id="question-panel" role="tabpanel" aria-labelledby={`question-tab-${tab}`}>
                {tab < asked.length ? renderQuestion(asked[tab], tab) : (
                  <>
                    <ol className="answer-summary">
                      {asked.map((q, n) => {
                        const given = values(q);
                        return (
                          <li key={q.question} data-unanswered={!given.length || undefined}>
                            <button type="button" className="link" onClick={() => setTab(n)}>{label(q, n)}</button> {q.question}
                            <div className="answer-value">{given.length ? given.join(", ") : "No answer yet"}</div>
                          </li>
                        );
                      })}
                    </ol>
                    {!complete && <p className="muted">Answer every question to send.</p>}
                    {error && <p className="form-error" role="alert">{error}</p>}
                    <div className="actions">{sendButton}</div>
                  </>
                )}
              </div>
            </>
          ) : (
            <>
              {renderQuestion(asked[0], 0)}
              {error && <p className="form-error" role="alert">{error}</p>}
              <div className="actions">{sendButton}</div>
            </>
          )}
        </form>
      ) : (
        <>
          {error && <p className="form-error" role="alert">{error}</p>}
          <div className="actions">
            <button type="button" className="btn primary" disabled={busy} onClick={() => send("accept", null)}>Allow</button>
            <button type="button" className="btn" disabled={busy} onClick={() => send("decline", null)}>Deny</button>
          </div>
        </>
      )}
    </div>
  );
}
