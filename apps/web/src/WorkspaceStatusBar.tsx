import { useEffect, useRef, useState } from 'react';
import { ApiError } from './apiError';
import { consumeWorkspaceEvents, workspaceStatusChangedEvent, type WorkspaceScope } from './workspaceEvents';

/** A workspace may offer a slot in its own top bar; status chips (such as storage banners) portal into it. */
export const workspaceStatusSlotEvent = 'gdp:workspace-status-slot';
const slotSelector = '[data-workspace-status-slot]';
export function announceWorkspaceStatusSlot() { window.dispatchEvent(new CustomEvent(workspaceStatusSlotEvent)); }
/** The workspace top bar slot, when the current page offers one; chips portal into it. */
export function useWorkspaceStatusSlot() {
  const [slot, setSlot] = useState<HTMLElement | null>(() => typeof document === 'undefined' ? null : document.querySelector<HTMLElement>(slotSelector));
  useEffect(() => {
    const update = () => setSlot(document.querySelector<HTMLElement>(slotSelector));
    update(); window.addEventListener(workspaceStatusSlotEvent, update);
    return () => window.removeEventListener(workspaceStatusSlotEvent, update);
  }, []);
  return slot?.isConnected ? slot : null;
}

export default function WorkspaceStatusBar({ scope }: { scope: WorkspaceScope; onSummary?: () => void }) {
  const cursor = useRef<string | undefined>(undefined);
  useEffect(() => {
    const controller = new AbortController(); let retry: ReturnType<typeof setTimeout> | undefined; let failures = 0; let running = false; let denied = false;
    cursor.current = undefined;
    const run = async () => {
      if (running || denied || controller.signal.aborted) return;
      running = true; retry = undefined;
      try {
        await consumeWorkspaceEvents(scope, controller.signal, event => {
          if (controller.signal.aborted) return;
          cursor.current = event.cursor; failures = 0;
          window.dispatchEvent(new CustomEvent(workspaceStatusChangedEvent, { detail: { scope, event } }));
        }, { cursor: cursor.current });
      } catch (problem) {
        if (controller.signal.aborted) return;
        if (problem instanceof ApiError && [401, 403, 404].includes(problem.status)) {
          denied = true;
          cursor.current = undefined;
          return;
        }
        if (problem instanceof ApiError && [409, 422].includes(problem.status)) cursor.current = undefined;
        failures += 1; retry = setTimeout(() => { void run(); }, Math.min(1000 * 2 ** Math.min(failures - 1, 4), 15000));
      } finally { running = false; }
    };
    const online = () => { if (retry) clearTimeout(retry); if (!controller.signal.aborted) { void run(); } };
    // One stream belongs to this project/storage and lives outside editor state.
    void run(); window.addEventListener('online', online);
    return () => { controller.abort(); if (retry) clearTimeout(retry); window.removeEventListener('online', online); };
  }, [scope.projectId]);
  return null;
}
