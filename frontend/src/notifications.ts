// Browser notifications (SPEC-3 "Notificações locais") of the notifiable events of `/api/events`. One open tab of the
// origin emits them: the one holding the Web Lock below (the next tab takes it over when that one closes), so an event
// notifies at most once whatever the number of tabs. The event stream has no replay: an event that happened before the
// tab's (re)connection never reaches it.
import { useState } from "react";

export type Notifiable = { project: string; plan: number; item: string; type: "submitted" | "question" | "done" | "blocked" | "plan_blocked" };

const BODY: Record<Notifiable["type"], string> = {
  submitted: "Submitted for review",
  question: "The agent has a question",
  done: "Moved to Done",
  blocked: "Card blocked",
  plan_blocked: "PLAN blocked",
};

let emitter = false;
navigator.locks?.request("omnimaestro-notifications", () => {
  emitter = true;
  return new Promise<never>(() => {}); // held until the tab goes away
});

const supported = () => "Notification" in window;

// Notify `event` unless this tab is not the emitter, has no permission, or is visible and focused; a click focuses the
// tab and opens the item's modal.
export function notify(event: Notifiable, open: (link: string) => void): void {
  if (!emitter || !supported() || Notification.permission !== "granted") return;
  if (document.visibilityState === "visible" && document.hasFocus()) return;
  const plan = String(event.plan).padStart(3, "0");
  const notification = new Notification(`${event.project} · PLAN-${plan} · ${event.item}`, { body: BODY[event.type] });
  notification.onclick = () => {
    window.focus();
    notification.close();
    open(`/?${new URLSearchParams({ project: event.project, plan, card: event.item })}`);
  };
}

// The "Enable notifications" action, shown while the browser has neither granted nor denied the permission.
export function useNotificationPermission() {
  const [permission, setPermission] = useState(() => (supported() ? Notification.permission : "denied"));
  const request = () => Notification.requestPermission().then(setPermission);
  return { asking: permission === "default", request };
}
