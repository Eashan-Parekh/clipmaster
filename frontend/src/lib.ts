import { useEffect, useRef, useSyncExternalStore, type CSSProperties } from "react";
import { flushSync } from "react-dom";

export const cx = (...parts: (string | false | null | undefined)[]) => parts.filter(Boolean).join(" ");

// ---------------------------------------------------------------- motion

/**
 * Apply a state change as a view transition: the browser animates from the old layout to the new one.
 * `motion` is put on <html> so CSS can pick a direction. Falls back to an instant change.
 */
export function transition(update: () => void, motion?: string) {
  const reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  if (!document.startViewTransition || reduced || document.hidden) { update(); return; }
  const root = document.documentElement;
  if (motion) root.dataset.motion = motion;
  const running = document.startViewTransition(() => flushSync(update));
  running.ready.catch(() => {});
  running.finished.finally(() => { if (root.dataset.motion === motion) delete root.dataset.motion; });
}

/** Elements sharing a name across two states morph into each other. */
export const named = (name: string | false, kind?: string): CSSProperties =>
  name ? ({ viewTransitionName: name, viewTransitionClass: kind } as CSSProperties) : {};

// ---------------------------------------------------------------- time & numbers

export function timecode(seconds: number): string {
  const s = Math.max(0, Math.floor(seconds));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const pad = (n: number) => String(n).padStart(2, "0");
  return h ? `${h}:${pad(m)}:${pad(s % 60)}` : `${m}:${pad(s % 60)}`;
}

export function span(seconds: number): string {
  const s = Math.round(seconds);
  if (s < 60) return `${s} sec`;
  const m = Math.floor(s / 60);
  if (m < 60) return s % 60 && m < 10 ? `${m} min ${s % 60} sec` : `${m} min`;
  return `${Math.floor(m / 60)} hr ${m % 60} min`;
}

export const day = (unix: number) => new Date(unix * 1000).toLocaleDateString(undefined, { day: "numeric", month: "short" });
export const hour = (unix: number) => new Date(unix * 1000).toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });
export const size = (bytes: number) => (bytes >= 1e9 ? `${(bytes / 1e9).toFixed(1)} GB` : `${Math.round(bytes / 1e6)} MB`);
export const plural = (n: number, word: string) => `${n} ${word}${n === 1 ? "" : "s"}`;

// ---------------------------------------------------------------- hooks

/** Run `task` repeatedly while the tab is visible, never overlapping itself. */
export function usePoll(task: () => Promise<unknown>, milliseconds: number, active: boolean) {
  const latest = useRef(task);
  latest.current = task;
  useEffect(() => {
    if (!active) return;
    let timer: number;
    let stopped = false;
    const tick = async () => {
      if (!document.hidden) await latest.current().catch(() => {});
      if (!stopped) timer = window.setTimeout(tick, milliseconds);
    };
    timer = window.setTimeout(tick, milliseconds);
    return () => { stopped = true; clearTimeout(timer); };
  }, [milliseconds, active]);
}

// ---------------------------------------------------------------- notices

export interface Notice { id: number; text: string; bad: boolean }
let notices: Notice[] = [];
let nextId = 1;
const listeners = new Set<() => void>();
const publish = (value: Notice[]) => { notices = value; listeners.forEach((l) => l()); };
export const dismiss = (id: number) => publish(notices.filter((n) => n.id !== id));
export function notify(text: string, bad = false) {
  const id = nextId++;
  publish([...notices, { id, text, bad }].slice(-3));
  window.setTimeout(() => dismiss(id), bad ? 9000 : 3500);
}
export const useNotices = () => useSyncExternalStore((l) => { listeners.add(l); return () => { listeners.delete(l); }; }, () => notices);
export const report = (error: unknown) => notify((error as Error).message, true);
