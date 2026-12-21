import { useCallback, useEffect, useRef } from 'react';
import { workspaceStatusChangedEvent, type WorkspaceEvent, type WorkspaceScope } from './workspaceEvents';

/**
 * Saves reach every open screen through the one project event stream that the status bar owns
 * (`resource.saved`/`catalog.updated`; `workspace.reset` means saves may have been missed).
 * Saves from the web, an external MCP client or another tab look the same here: each screen
 * re-reads its own original and compares digests, so its own saves become no-ops.
 */
export const savedResourceEventKinds: ReadonlySet<string> = new Set(['resource.saved', 'catalog.updated', 'workspace.reset']);
const defaultDelay = 300; const busyRetryDelay = 1000; const maxBusyRetries = 30;

export function savedResourceEventMatches(value: Event, scope: WorkspaceScope): boolean {
  const detail: unknown = (value as CustomEvent).detail;
  if (!detail || typeof detail !== 'object' || !('scope' in detail) || !('event' in detail)) return false;
  const target = detail.scope as Partial<WorkspaceScope> | null; const event = detail.event as Partial<WorkspaceEvent> | null;
  return !!target && !!event && target.projectId === scope.projectId
    && typeof event.type === 'string' && savedResourceEventKinds.has(event.type);
}

/** `run` resolves `true` when a save of this screen is in flight and the check should wait. */
export type SavedResourceCheck = () => Promise<boolean | void> | boolean | void;
export interface SavedResourceSubscription { stop: () => void; trigger: () => void }

/** Debounced, single-flight checks after each matching save in `scope`. */
export function subscribeSavedResources(scope: WorkspaceScope, run: SavedResourceCheck, delay = defaultDelay): SavedResourceSubscription {
  let timer: ReturnType<typeof setTimeout> | undefined; let running = false; let pending = false; let stopped = false; let retries = 0;
  const schedule = (wait: number) => {
    if (stopped) return;
    if (timer !== undefined) clearTimeout(timer);
    timer = setTimeout(() => { timer = undefined; void execute(); }, wait);
  };
  const execute = async () => {
    if (stopped) return;
    if (running) { pending = true; return; }
    running = true; pending = false; let retry = false;
    try { retry = (await run()) === true; } catch { retry = false; }
    finally { running = false; }
    if (stopped) return;
    if (retry && retries < maxBusyRetries) { retries += 1; schedule(busyRetryDelay); return; }
    retries = 0;
    if (pending) schedule(delay);
  };
  const listener = (value: Event) => { if (savedResourceEventMatches(value, scope)) { retries = 0; schedule(delay); } };
  window.addEventListener(workspaceStatusChangedEvent, listener);
  return {
    stop: () => { stopped = true; if (timer !== undefined) clearTimeout(timer); window.removeEventListener(workspaceStatusChangedEvent, listener); },
    trigger: () => { retries = 0; schedule(delay); },
  };
}

/** React binding: the latest `run` closure is used, and the returned function schedules a check. */
export function useSavedResourceRefresh(scope: WorkspaceScope | null, run: SavedResourceCheck, delay = defaultDelay): () => void {
  const runRef = useRef(run); runRef.current = run;
  const subscription = useRef<SavedResourceSubscription | null>(null);
  const projectId = scope?.projectId;
  useEffect(() => {
    if (!projectId) return;
    const current = subscribeSavedResources({ projectId }, () => runRef.current(), delay);
    subscription.current = current;
    return () => { current.stop(); if (subscription.current === current) subscription.current = null; };
  }, [projectId, delay]);
  return useCallback(() => { subscription.current?.trigger(); }, []);
}
