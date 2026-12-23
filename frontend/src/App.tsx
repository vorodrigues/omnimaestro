import { useCallback, useEffect, useRef, useState } from "react";
import { type Board as BoardData, DEFAULT_FILTERS, type Filters, fetchBoard, fetchProjects } from "./api";
import Board, { type Selection } from "./Board";
import CardModal from "./CardModal";
import FilterBar from "./FilterBar";
import { type Notifiable, notify, useNotificationPermission } from "./notifications";

// The card of the deep link `/?project=<name>&plan=<nnn>&card=<SPEC|PLAN|CARD-kk>[&revision=<r>]` (the detail modal
// opens on it; a SPEC/PLAN of the given revision, default the latest).
function selectionFromUrl(): Selection | null {
  const params = new URLSearchParams(window.location.search);
  const [project, plan, card, revision] = [params.get("project"), params.get("plan"), params.get("card"), params.get("revision")];
  return project && plan && card ? { project, plan: Number(plan), card, ...(revision ? { revision: Number(revision) } : {}) } : null;
}

export default function App() {
  const [filters, setFilters] = useState<Filters>(DEFAULT_FILTERS);
  const [board, setBoard] = useState<BoardData | null>(null);
  const [allProjects, setAllProjects] = useState<string[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [selected, setSelected] = useState<Selection | null>(selectionFromUrl);
  const latest = useRef(0);
  const notifications = useNotificationPermission();

  const refresh = useCallback(async () => {
    const call = ++latest.current;
    try {
      const [data, projects] = await Promise.all([fetchBoard(filters), fetchProjects()]);
      if (call !== latest.current) return; // a newer query (other filters) is on its way
      setBoard(data);
      setAllProjects(projects.map((p) => p.name));
      setError(null);
    } catch (e) {
      if (call === latest.current) setError((e as Error).message);
    }
  }, [filters]);

  useEffect(() => {
    refresh();
  }, [refresh]);

  // Live updates: the event snapshots are unfiltered, so any state change triggers a filtered refetch
  // (also on `ready`, which follows every reconnection and covers the events missed meanwhile).
  // The open card's modal reads its detail again on every event of its Plan (and on `ready`), so Approve and
  // Regenerate always carry the version on screen.
  const [planTick, setPlanTick] = useState(0);
  const selectedRef = useRef(selected);
  selectedRef.current = selected;
  const refreshRef = useRef(refresh);
  refreshRef.current = refresh;
  useEffect(() => {
    let timer: number | undefined;
    const source = new EventSource("/api/events");
    source.onmessage = (message) => {
      window.clearTimeout(timer);
      timer = window.setTimeout(() => refreshRef.current(), 100);
      const event = JSON.parse(message.data) as { kind: string; project?: string; plan?: number; notification?: Notifiable | null };
      if (event.notification) {
        notify(event.notification, (link) => {
          window.history.pushState(null, "", link);
          setSelected(selectionFromUrl());
        });
      }
      const open = selectedRef.current;
      if (open && (event.kind === "ready" || (event.project === open.project && event.plan === open.plan))) setPlanTick((n) => n + 1);
    };
    return () => {
      window.clearTimeout(timer);
      source.close();
    };
  }, []);

  useEffect(() => {
    const onPop = () => setSelected(selectionFromUrl());
    window.addEventListener("popstate", onPop);
    return () => window.removeEventListener("popstate", onPop);
  }, []);

  const select = (selection: Selection, link: string) => {
    window.history.pushState(null, "", link);
    setSelected(selection);
  };
  const close = useCallback(() => {
    window.history.pushState(null, "", "/");
    setSelected(null);
  }, []);

  return (
    <div className="app">
      <header className="topbar">
        <h1>Omnimaestro</h1>
        <FilterBar filters={filters} onChange={setFilters} />
        {board?.agents.in_use != null && (
          <span className="badge agents" title="Agent sessions in use / --max-concurrent-agents">
            Agents {board.agents.in_use}/{board.agents.max}
          </span>
        )}
        {notifications.asking && <button type="button" className="btn sm enable-notifications" onClick={notifications.request}>Enable notifications</button>}
      </header>
      {error && <div className="banner error">{error}</div>}
      {board && board.errors.length > 0 && (
        <div className="banner warning">
          <strong>Unreadable files</strong>
          <ul>
            {board.errors.map((e) => (
              <li key={e.path}>
                <code>{e.path}</code>: {e.error.replace(`${e.path}: `, "")}
              </li>
            ))}
          </ul>
        </div>
      )}
      {board === null ? (
        !error && <p className="loading">Loading the board...</p>
      ) : (
        <Board board={board} allProjects={allProjects} filters={filters} selected={selected} onSelect={select} onChanged={refresh} />
      )}
      {selected && (
        <CardModal
          key={`${selected.project}/${selected.plan}/${selected.card}/${selected.revision ?? ""}`} selection={selected} tick={planTick} onClose={close} onChanged={refresh}
        />
      )}
    </div>
  );
}
