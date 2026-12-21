import { beforeEach, describe, expect, it, vi } from 'vitest';
vi.mock('./project', () => ({ projectEventStream: vi.fn() }));
import { projectEventStream } from './project';
import { ApiError } from './apiError';
import { consumeWorkspaceEvents, validateWorkspaceEvent, validateWorkspaceSnapshot, type WorkspaceEvent, type WorkspaceStatusSnapshot } from './workspaceEvents';

const scope = { projectId: 'proj_' + '1'.repeat(32) }; const epoch = 'a'.repeat(32);
function snapshot(sequence = 1, currentEpoch = epoch): WorkspaceStatusSnapshot {
  return { project_id: scope.projectId, epoch: currentEpoch, sequence, cursor: `${currentEpoch}:${sequence}`, observed_at: '2026-10-16T00:00:00Z', synced: false,
    storage: { status: 'ready', coverage: { complete: true, scope: 'journal_and_pending_paths', codes: [] }, journal: 'initialized', generation: 2, pending_count: 1, saved: true, committed: false, recovery_required: false, reconciliation_required: false, pending_conflict_count: 0, conflict_scope: 'pending_paths' },
    git: { status: 'ready', coverage: { complete: true, scope: 'local_tracked_git', codes: [] }, head_oid: 'b'.repeat(40), branch: 'dev', detached: false, remote_configured: false, remote_sync: 'unverified', tracked_changed_count: 0, staged_count: 0, unstaged_count: 0 },
    jobs: [{ id: 'sreview_one', kind: 'sheet-schema-reviews', request_id: 'req_one', revision: 1, status: 'running', operation_id: null } as WorkspaceStatusSnapshot['jobs'][number]], source_manifest: 'c'.repeat(64), external_change: false, issues: [] };
}
function event(sequence = 1, type: WorkspaceEvent['type'] = 'workspace.snapshot', currentEpoch = epoch): WorkspaceEvent {
  return { project_id: scope.projectId, epoch: currentEpoch, sequence, cursor: `${currentEpoch}:${sequence}`, type, occurred_at: '2026-10-16T00:00:00Z', request_id: null, operation_id: null, resource_ids: [], generation: 2, job: null, snapshot: ['workspace.snapshot', 'workspace.reset'].includes(type) ? snapshot(sequence, currentEpoch) : null, preview_text: null };
}
function frame(value: WorkspaceEvent, ending = '\n') { return `id: ${value.cursor}${ending}event: ${value.type}${ending}data: ${JSON.stringify(value)}${ending}${ending}`; }
function stream(chunks: Uint8Array[], cancel = vi.fn()) {
  const body = new ReadableStream<Uint8Array>({ start(controller) { chunks.forEach(chunk => controller.enqueue(chunk)); controller.close(); }, cancel });
  vi.mocked(projectEventStream).mockResolvedValue(new Response(body, { headers: { 'Content-Type': 'text/event-stream' } }));
  return body;
}
const encoded = (text: string) => new TextEncoder().encode(text);
beforeEach(() => vi.mocked(projectEventStream).mockReset());

describe('validated workspace snapshots and event frames', () => {
  it('decodes split UTF-8, CRLF boundaries and heartbeat comments without losing literal text', async () => {
    const value = { ...event(), preview_text: '강화 <script>literal</script>' };
    const bytes = encoded(': heartbeat\r\n\r\n' + frame(value, '\r\n')); const chunks = Array.from({ length: Math.ceil(bytes.length / 7) }, (_, index) => bytes.slice(index * 7, index * 7 + 7));
    const cancel = vi.fn(); const body = stream(chunks, cancel); const controller = new AbortController(); const seen: WorkspaceEvent[] = []; const connected = vi.fn();
    await consumeWorkspaceEvents(scope, controller.signal, item => { seen.push(item); controller.abort(); }, { onConnected: connected });
    expect(seen).toEqual([value]); expect(connected).toHaveBeenCalledOnce(); expect(body.locked).toBe(false);
    expect(projectEventStream).toHaveBeenCalledWith(expect.stringContaining(`/projects/${scope.projectId}/workspace/events`), expect.objectContaining({ signal: controller.signal }));
  });
  it('drops replay duplicates and accepts only the next sequence for the current epoch', async () => {
    stream([encoded(frame(event(1)) + frame(event(1)) + frame(event(2, 'job.progress')))]);
    const controller = new AbortController(); const seen: number[] = [];
    await consumeWorkspaceEvents(scope, controller.signal, item => { seen.push(item.sequence); if (item.sequence === 2) controller.abort(); });
    expect(seen).toEqual([1, 2]);
  });
  it('reconnects with the exact cursor and rejects gaps before publishing mixed state', async () => {
    stream([encoded(frame(event(3, 'job.progress')))]); const seen = vi.fn();
    await expect(consumeWorkspaceEvents(scope, new AbortController().signal, seen, { cursor: `${epoch}:1` })).rejects.toMatchObject({ status: 409 });
    expect(seen).not.toHaveBeenCalled(); expect(projectEventStream).toHaveBeenCalledWith(expect.any(String), expect.objectContaining({ cursor: `${epoch}:1` }));
  });
  it('requires a reset or snapshot for another epoch and accepts reset followed by contiguous events', async () => {
    const other = 'd'.repeat(32); stream([encoded(frame(event(40, 'workspace.reset', other)) + frame(event(41, 'job.completed', other)))]);
    const controller = new AbortController(); const seen: number[] = [];
    await consumeWorkspaceEvents(scope, controller.signal, item => { seen.push(item.sequence); if (item.sequence === 41) controller.abort(); }, { cursor: `${epoch}:3` });
    expect(seen).toEqual([40, 41]);
    stream([encoded(frame(event(1, 'job.progress', other)))]);
    await expect(consumeWorkspaceEvents(scope, new AbortController().signal, vi.fn(), { cursor: `${epoch}:3` })).rejects.toMatchObject({ status: 409 });
  });
  it.each([{ project_id: 'proj_other' }, { sequence: true }, { cursor: `${epoch}:99` }, { preview_text: 'x'.repeat(4097) }, { generation: -1 }])('rejects foreign or unbounded event fields: %o', patch => {
    const value = { ...event(), ...patch } as WorkspaceEvent;
    expect(() => validateWorkspaceEvent(scope, value, value.cursor, value.type)).toThrow(ApiError);
  });
  it('rejects event header and nested snapshot identity disagreements', () => {
    const value = event();
    expect(() => validateWorkspaceEvent(scope, value, `${epoch}:2`, value.type)).toThrow();
    expect(() => validateWorkspaceEvent(scope, value, value.cursor, 'job.progress')).toThrow();
    expect(() => validateWorkspaceEvent(scope, { ...value, snapshot: snapshot(2) }, value.cursor, value.type)).toThrow();
    expect(() => validateWorkspaceSnapshot(scope, { ...snapshot(), jobs: [...snapshot().jobs, ...snapshot().jobs] })).toThrow();
    expect(() => validateWorkspaceSnapshot(scope, { ...snapshot(), synced: true } as unknown as WorkspaceStatusSnapshot)).toThrow();
  });
  it('rejects malformed request/time identities and a job belonging to a different request', () => {
    const value = event(1, 'job.progress');
    for (const patch of [{ request_id: 'req_/private' }, { operation_id: 'op_/private' }, { occurred_at: 'not-a-time' }, { request_id: 'req_other', job: snapshot().jobs[0] }]) {
      expect(() => validateWorkspaceEvent(scope, { ...value, ...patch }, value.cursor, value.type)).toThrow();
    }
  });
  it.each([401, 403, 404])('surfaces a stream authority failure %s without publishing old or error state', async status => {
    stream([encoded(`event: workspace.error\ndata: ${JSON.stringify({ status })}\n\n`)]); const seen = vi.fn();
    await expect(consumeWorkspaceEvents(scope, new AbortController().signal, seen)).rejects.toMatchObject({ status });
    expect(seen).not.toHaveBeenCalled();
  });
  it.each(['data: {"unfinished":', 'id: no-data\nevent: job.progress\ndata: {}'])('does not publish a truncated frame and reports a closed connection: %s', async raw => {
    stream([encoded(raw)]); const seen = vi.fn();
    await expect(consumeWorkspaceEvents(scope, new AbortController().signal, seen)).rejects.toMatchObject({ status: 0 }); expect(seen).not.toHaveBeenCalled();
  });
  it('rejects malformed JSON, oversized frames and invalid UTF-8 before publication', async () => {
    for (const bytes of [encoded('data: invalid JSON\n\n'), encoded('data: ' + 'x'.repeat(1048577)), new Uint8Array([255])]) {
      const body = stream([bytes]); const seen = vi.fn(); await expect(consumeWorkspaceEvents(scope, new AbortController().signal, seen)).rejects.toThrow();
      expect(seen).not.toHaveBeenCalled(); expect(body.locked).toBe(false);
    }
  });
  it('releases an already aborted reader and propagates an abort while awaiting a chunk', async () => {
    const controller = new AbortController(); controller.abort(); const cancel = vi.fn(); const body = stream([], cancel);
    await consumeWorkspaceEvents(scope, controller.signal, vi.fn()); expect(body.locked).toBe(false);
    const pending = new AbortController();
    const live = new ReadableStream<Uint8Array>({ start(reader) { pending.signal.addEventListener('abort', () => reader.error(new DOMException('Aborted', 'AbortError')), { once: true }); } });
    vi.mocked(projectEventStream).mockResolvedValue(new Response(live, { headers: { 'Content-Type': 'text/event-stream' } }));
    const consumed = consumeWorkspaceEvents(scope, pending.signal, vi.fn()); await Promise.resolve(); pending.abort();
    await expect(consumed).rejects.toMatchObject({ name: 'AbortError' }); expect(live.locked).toBe(false);
  });
});
