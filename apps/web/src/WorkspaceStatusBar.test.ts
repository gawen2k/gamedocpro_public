import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, createElement, Fragment } from 'react';
import { createRoot, type Root } from 'react-dom/client';
vi.mock('./project', () => ({ projectEventStream: vi.fn() }));
import { projectEventStream } from './project';
import WorkspaceStatusBar from './WorkspaceStatusBar';
import { workspaceStatusChangedEvent, type WorkspaceEvent, type WorkspaceScope, type WorkspaceStatusSnapshot } from './workspaceEvents';

const scope = { projectId: 'proj_' + '1'.repeat(32) }; const epoch = 'a'.repeat(32);
function snapshot(sequence = 1, selected: WorkspaceScope = scope): WorkspaceStatusSnapshot {
  return { project_id: selected.projectId, epoch, sequence, cursor: `${epoch}:${sequence}`, observed_at: '2026-10-16T00:00:00Z', synced: false,
    storage: { status: 'ready', coverage: { complete: true, scope: 'journal_and_pending_paths', codes: [] }, journal: 'initialized', generation: 2, pending_count: 1, saved: true, committed: false, recovery_required: false, reconciliation_required: false, pending_conflict_count: 0, conflict_scope: 'pending_paths' },
    git: { status: 'ready', coverage: { complete: true, scope: 'local_tracked_git', codes: [] }, head_oid: 'b'.repeat(40), branch: 'dev', detached: false, remote_configured: false, remote_sync: 'unverified', tracked_changed_count: 0, staged_count: 0, unstaged_count: 0 },
    jobs: [{ id: 'sreview_one', kind: 'sheet-schema-reviews', request_id: 'req_one', revision: 1, status: 'running', operation_id: null } as WorkspaceStatusSnapshot['jobs'][number]], source_manifest: 'c'.repeat(64), external_change: false, issues: [] };
}
function event(sequence = 1, selected: WorkspaceScope = scope, patch: Partial<WorkspaceEvent> = {}): WorkspaceEvent {
  return { project_id: selected.projectId, epoch, sequence, cursor: `${epoch}:${sequence}`, type: 'workspace.snapshot', occurred_at: '2026-10-16T00:00:00Z', request_id: null, operation_id: null, resource_ids: [], generation: 2, job: null, snapshot: snapshot(sequence, selected), preview_text: null, ...patch };
}
type Connection = { signal: AbortSignal; cursor?: string; send: (value: WorkspaceEvent) => void; denied: (status: number) => void; end: () => void; aborted: boolean };
let root: Root; let container: HTMLDivElement; let connections: Connection[];
const summary = vi.fn();
beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true); vi.useFakeTimers(); summary.mockReset(); connections = []; vi.mocked(projectEventStream).mockReset();
  vi.mocked(projectEventStream).mockImplementation(async (_path, options) => {
    let writer: ReadableStreamDefaultController<Uint8Array>; let closed = false;
    const entry: Connection = { signal: options.signal, cursor: options.cursor, send(value) { if (!closed) writer.enqueue(new TextEncoder().encode(`id: ${value.cursor}\nevent: ${value.type}\ndata: ${JSON.stringify(value)}\n\n`)); }, denied(status) { if (!closed) writer.enqueue(new TextEncoder().encode(`event: workspace.error\ndata: ${JSON.stringify({ status })}\n\n`)); }, end() { if (!closed) { closed = true; writer.close(); } }, aborted: false };
    const body = new ReadableStream<Uint8Array>({ start(controller) { writer = controller; options.signal.addEventListener('abort', () => { entry.aborted = true; if (!closed) { closed = true; writer.error(new DOMException('Aborted', 'AbortError')); } }, { once: true }); }, cancel() { closed = true; } });
    connections.push(entry); return new Response(body, { headers: { 'Content-Type': 'text/event-stream' } });
  });
  container = document.createElement('div'); document.body.append(container); root = createRoot(container);
});
afterEach(async () => { await act(async () => root.unmount()); container.remove(); vi.useRealTimers(); vi.unstubAllGlobals(); });
async function flush() { await Promise.resolve(); await Promise.resolve(); await Promise.resolve(); }
async function render(selected: WorkspaceScope = scope) {
  await act(async () => root.render(createElement(Fragment, {}, createElement('textarea', { 'aria-label': '기존 문서 초안', defaultValue: '저장하지 않은 원문 001\n' }), createElement(WorkspaceStatusBar, { scope: selected, onSummary: summary }))));
}
async function send(value: WorkspaceEvent, index = connections.length - 1) { await act(async () => { connections[index].send(value); await flush(); }); }

describe('workspace status connection ownership and editor independence', () => {
  it('dispatches workspace status events without rendering a status button while preserving the existing editor', async () => {
    const listener = vi.fn(); window.addEventListener(workspaceStatusChangedEvent, listener);
    try {
      await render(); const input = container.querySelector<HTMLTextAreaElement>('textarea')!; input.value = '새 편집 초안·한글 조합 007';
      await send(event());
      expect(container.querySelector('.workspace-status')).toBeNull();
      expect(container.querySelector('.workspace-status-toggle')).toBeNull();
      const value = snapshot(2); value.external_change = true; value.storage.recovery_required = true;
      await send(event(2, scope, { snapshot: value }));
      expect(container.querySelector('textarea')).toBe(input); expect(input.value).toBe('새 편집 초안·한글 조합 007'); expect(summary).not.toHaveBeenCalled(); expect(listener).toHaveBeenCalledTimes(2);
      expect(vi.mocked(projectEventStream).mock.calls.every(([path]) => path.endsWith('/workspace/events'))).toBe(true);
    } finally { window.removeEventListener(workspaceStatusChangedEvent, listener); }
  });
  it('reconnects with the last cursor without replacing drafts', async () => {
    await render(); const input = container.querySelector<HTMLTextAreaElement>('textarea')!; await send(event());
    await act(async () => { connections[0].end(); await flush(); });
    await act(async () => vi.advanceTimersByTimeAsync(999)); expect(connections).toHaveLength(1);
    await act(async () => vi.advanceTimersByTimeAsync(1)); expect(connections).toHaveLength(2); expect(connections[1].cursor).toBe(`${epoch}:1`);
    const latest = snapshot(2); latest.storage.pending_count = 0; latest.storage.committed = true; latest.jobs = [];
    await send(event(2, scope, { snapshot: latest })); expect(input.value).toBe('저장하지 않은 원문 001\n');
  });
  it('caps reconnect backoff at fifteen seconds instead of opening an immediate retry loop', async () => {
    await render();
    for (const delay of [1000, 2000, 4000, 8000, 15000, 15000]) {
      const before = connections.length; await act(async () => { connections[before - 1].end(); await flush(); });
      await act(async () => vi.advanceTimersByTimeAsync(delay - 1)); expect(connections).toHaveLength(before);
      await act(async () => vi.advanceTimersByTimeAsync(1)); expect(connections).toHaveLength(before + 1);
    }
  });
  it.each([401, 403, 404])('stops reconnecting after authority failure %s and retains editor text', async status => {
    await render(); await send(event());
    await act(async () => { connections[0].denied(status); await flush(); });
    expect(container.querySelector<HTMLTextAreaElement>('textarea')!.value).toBe('저장하지 않은 원문 001\n');
    await act(async () => vi.advanceTimersByTimeAsync(60000)); expect(connections).toHaveLength(1);
  });
  it('discards an invalid sequence cursor before reconnecting to a fresh snapshot', async () => {
    const listener = vi.fn(); window.addEventListener(workspaceStatusChangedEvent, listener);
    try {
      await render(); await send(event()); await send(event(3, scope, { type: 'job.progress', snapshot: null }));
      await act(async () => vi.advanceTimersByTimeAsync(1000)); expect(connections[1].cursor).toBeUndefined();
      await send(event(20, scope, { type: 'workspace.reset', snapshot: snapshot(20) })); expect(listener).toHaveBeenCalledTimes(2);
    } finally { window.removeEventListener(workspaceStatusChangedEvent, listener); }
  });
  it('owns one live stream even when the browser sends duplicate online notifications', async () => {
    await render(); await send(event());
    await act(async () => { window.dispatchEvent(new Event('online')); window.dispatchEvent(new Event('online')); await flush(); });
    expect(connections).toHaveLength(1);
  });
  it('aborts the old scope and unmounted stream without allowing a reconnect or stale state', async () => {
    await render(); await send(event());
    const next: WorkspaceScope = { projectId: 'proj_' + '2'.repeat(32) };
    await render(next); expect(connections[0].signal.aborted).toBe(true); expect(connections[0].aborted).toBe(true); expect(connections).toHaveLength(2);
    expect(connections[1].cursor).toBeUndefined();
    expect(vi.mocked(projectEventStream).mock.calls[1][0]).toContain(`${next.projectId}/workspace/events`);
    await send(event(1, next)); await act(async () => root.render(null)); expect(connections[1].signal.aborted).toBe(true);
    await act(async () => { window.dispatchEvent(new Event('online')); await vi.advanceTimersByTimeAsync(60000); }); expect(connections).toHaveLength(2);
  });
  it('renders no status button even when a workspace status slot is present', async () => {
    const slot = document.createElement('div'); slot.setAttribute('data-workspace-status-slot', ''); document.body.appendChild(slot);
    try {
      await render(); await send(event());
      expect(slot.querySelector('.workspace-status')).toBeNull();
      expect(container.querySelector('.workspace-status')).toBeNull();
    } finally { slot.remove(); }
  });
});
