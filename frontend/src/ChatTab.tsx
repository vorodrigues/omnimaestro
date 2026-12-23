import { type FormEvent, type KeyboardEvent, type ReactNode, useCallback, useEffect, useRef, useState } from "react";
import { type ChatItem, cardPath, fetchChat, revisionQuery, sendChat } from "./api";
import type { Selection } from "./Board";

// Chat with the card's current session, as Omnigent's: the history (GET C/chat) refreshed on the live events of the
// session (C/chat/stream: no replay, so the history is read after `omnimaestro.ready`; reconnect after `omnimaestro.end`).
// The parent remounts it (key) when the current session changes. `footer` (the pending question's answer form) ends the
// history; a new `footerKey` scrolls to it.

const TEXT_BLOCKS = new Set(["input_text", "output_text", "text"]);
const squash = (text: string) => text.split(/\s+/).join(" ").trim();

function itemText(item: ChatItem): string {
  if (typeof item.content === "string") return item.content;
  return (item.content ?? []).filter((p) => TEXT_BLOCKS.has(p.type) && typeof p.text === "string").map((p) => p.text).join("\n");
}

type Pending = { text: string; after: number }; // sent, not in the history yet (`after`: history length when sent)

export default function ChatTab({ s, footer, footerKey }: { s: Selection; footer?: ReactNode; footerKey?: string }) {
  const [items, setItems] = useState<ChatItem[] | null>(null);
  const [streaming, setStreaming] = useState("");
  const [working, setWorking] = useState(false);
  const [pending, setPending] = useState<Pending[]>([]);
  const [text, setText] = useState("");
  const [sending, setSending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [connection, setConnection] = useState<"connecting" | "live" | "lost">("connecting");
  const scroller = useRef<HTMLDivElement>(null);

  const load = useCallback(async () => {
    try {
      const { items } = await fetchChat(s);
      setItems(items);
      setStreaming("");
      setPending((p) => p.filter((m) => !items.slice(m.after).some((i) => i.type === "message" && i.role === "user" && squash(itemText(i)) === squash(m.text))));
    } catch (e) {
      setError((e as Error).message);
    }
  }, [s]);

  useEffect(() => {
    let source: EventSource | null = null;
    let timer: number | undefined;
    let reconnect: number | undefined;
    let closed = false;
    const refresh = () => {
      window.clearTimeout(timer);
      timer = window.setTimeout(load, 150);
    };
    const connect = () => {
      source = new EventSource(`${cardPath(s)}/chat/stream${revisionQuery(s)}`);
      source.onmessage = (message) => {
        const { event, data } = JSON.parse(message.data) as { event: string; data: Record<string, unknown> };
        if (event === "omnimaestro.ready") {
          setConnection("live");
          load();
        } else if (event === "omnimaestro.end") {
          source?.close();
          if (!closed) reconnect = window.setTimeout(connect, 500);
        } else if (event === "response.output_text.delta" && typeof data?.delta === "string") {
          setWorking(true);
          setStreaming((t) => t + data.delta);
        } else if (event === "session.status") {
          setWorking(data?.status === "running");
          refresh();
        } else if (event !== "omnimaestro.error") {
          refresh();
        }
      };
      source.onerror = () => {
        if (source?.readyState === EventSource.CLOSED) {
          setConnection("lost");
          if (!closed) reconnect = window.setTimeout(connect, 3000);
        }
      };
    };
    connect();
    return () => {
      closed = true;
      window.clearTimeout(timer);
      window.clearTimeout(reconnect);
      source?.close();
    };
  }, [s, load]);

  useEffect(() => {
    scroller.current?.scrollTo({ top: scroller.current.scrollHeight });
  }, [items, streaming, pending, footerKey]);

  const send = async (e?: FormEvent) => {
    e?.preventDefault();
    const message = text.trim();
    if (!message || sending) return;
    setSending(true);
    setError(null);
    try {
      await sendChat(s, message);
      setPending((p) => [...p, { text: message, after: items?.length ?? 0 }]);
      setText("");
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setSending(false);
    }
  };
  const onKey = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      send();
    }
  };

  const outputs = new Map<string, string>();
  for (const item of items ?? []) {
    const call = (item as { call_id?: string }).call_id;
    const output = (item as { output?: unknown }).output;
    if (item.type === "function_call_output" && call) outputs.set(call, typeof output === "string" ? output : JSON.stringify(output));
  }

  return (
    <div className="chat">
      <div className="chat-scroll" ref={scroller} data-testid="chat-transcript">
        {items === null && !error && <p className="muted">Loading the conversation...</p>}
        {items?.length === 0 && pending.length === 0 && <p className="muted empty-state">No messages yet.</p>}
        {items?.map((item) => <ChatRow key={item.id} item={item} outputs={outputs} />)}
        {pending.map((m, n) => (
          <div key={`pending-${n}`} className="msg user pending" data-role="user"><div className="msg-body">{m.text}</div></div>
        ))}
        {streaming && <div className="msg assistant" data-role="assistant"><div className="msg-body">{streaming}</div></div>}
        {working && !streaming && <div className="working" aria-live="polite">Working...</div>}
        {footer}
      </div>
      {error && <p className="form-error" role="alert">{error}</p>}
      <form className="composer" onSubmit={send} aria-label="Send a message">
        <textarea
          className="composer-input" name="message" autoComplete="off" rows={2} value={text} onChange={(e) => setText(e.target.value)} onKeyDown={onKey}
          placeholder="Message the agent" aria-label="Message"
        />
        <div className="composer-actions">
          <span className="muted">{connection === "live" ? "Live" : connection === "lost" ? "Reconnecting..." : "Connecting..."}</span>
          <button type="submit" className="btn primary send" disabled={sending || !text.trim()} aria-label="Send">↑</button>
        </div>
      </form>
    </div>
  );
}

function ChatRow({ item, outputs }: { item: ChatItem; outputs: Map<string, string> }) {
  if (item.type === "message" && (item.role === "user" || item.role === "assistant")) {
    const text = itemText(item);
    if (!text) return null;
    return (
      <div className={`msg ${item.role}`} data-role={item.role} data-message-id={item.id}>
        <div className="msg-body">{text}</div>
      </div>
    );
  }
  if (item.type === "function_call") {
    const call = (item as { call_id?: string }).call_id;
    const output = call ? outputs.get(call) : undefined;
    return (
      <details className="tool-row">
        <summary><span className="tool-name">{item.name ?? "tool"}</span></summary>
        {item.arguments && <pre>{item.arguments}</pre>}
        {output && <pre className="tool-output">{output}</pre>}
      </details>
    );
  }
  if (item.type === "error") return <div className="msg error" role="status">{item.message ?? item.code}</div>;
  return null;
}
