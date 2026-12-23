import { useEffect, useRef, useState } from "react";
import { FitAddon } from "@xterm/addon-fit";
import { Terminal } from "@xterm/xterm";
import "@xterm/xterm/css/xterm.css";
import { cardPath, revisionQuery } from "./api";
import type { Selection } from "./Board";

// The card's current session terminal, read-only (WS C/terminal: binary ANSI frames down, only resize messages up),
// in xterm.js with Omnigent's terminal theme and code font (assets/TerminalView-*.js, codeFontPreferences-*.js).
// The parent remounts it (key) when the current session changes.

const FONT = "'Geist Mono Variable', ui-monospace, SFMono-Regular, 'SF Mono', Menlo, Consolas, monospace";
const THEMES = {
  light: { background: "#ffffff", foreground: "#18181b", cursor: "#0891b2", cursorAccent: "#ffffff", selectionBackground: "#0891b233", black: "#18181b", brightBlack: "#e4e4e7", white: "#3f3f46", brightWhite: "#18181b" },
  dark: { background: "#131517", foreground: "#e4e4e7", cursor: "#22d3ee", cursorAccent: "#131517", selectionBackground: "#22d3ee33", black: "#09090b", brightBlack: "#71717a" },
};

export default function TerminalTab({ s }: { s: Selection }) {
  const host = useRef<HTMLDivElement>(null);
  const [state, setState] = useState<{ status: "connecting" | "open" | "closed"; reason?: string }>({ status: "connecting" });
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    const dark = document.documentElement.classList.contains("dark");
    const term = new Terminal({
      fontFamily: FONT, fontSize: 13, lineHeight: 1, cursorBlink: false, disableStdin: true, scrollback: 5000, theme: dark ? THEMES.dark : THEMES.light,
    });
    const fit = new FitAddon();
    term.loadAddon(fit);
    term.open(host.current!);
    term.textarea?.setAttribute("name", "terminal-input"); // xterm's hidden input (stdin is disabled)
    term.textarea?.setAttribute("autocomplete", "off");
    const scheme = window.location.protocol === "https:" ? "wss" : "ws";
    const ws = new WebSocket(`${scheme}://${window.location.host}${cardPath(s)}/terminal${revisionQuery(s)}`);
    ws.binaryType = "arraybuffer";
    const resize = () => {
      try {
        fit.fit();
      } catch {
        return; // not laid out yet
      }
      if (ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ type: "resize", cols: term.cols, rows: term.rows }));
    };
    setState({ status: "connecting" });
    ws.onopen = () => {
      setState({ status: "open" });
      resize();
    };
    ws.onmessage = (e) => term.write(typeof e.data === "string" ? e.data : new Uint8Array(e.data as ArrayBuffer));
    ws.onclose = (e) => setState({ status: "closed", reason: e.reason || (e.code === 1000 ? "The terminal ended." : `Closed (code ${e.code}).`) });
    const observer = new ResizeObserver(resize);
    observer.observe(host.current!);
    return () => {
      observer.disconnect();
      ws.onclose = ws.onmessage = null;
      // Closing a socket still connecting logs a browser error: close it once open instead.
      if (ws.readyState === WebSocket.CONNECTING) ws.onopen = () => ws.close();
      else ws.close();
      term.dispose();
    };
  }, [s, attempt]);

  return (
    <div className="terminal">
      <div className="terminal-bar">
        <span className={`dot ${state.status}`} aria-hidden />
        <span className="muted" data-testid="terminal-status">
          {state.status === "open" ? "Attached (read-only)" : state.status === "connecting" ? "Connecting..." : state.reason}
        </span>
        {state.status === "closed" && <button type="button" className="btn sm" onClick={() => setAttempt((n) => n + 1)}>Reconnect</button>}
      </div>
      <div className="terminal-host" ref={host} data-testid="terminal" />
    </div>
  );
}
