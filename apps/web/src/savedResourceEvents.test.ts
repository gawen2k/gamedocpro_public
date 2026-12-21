import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { savedResourceEventMatches, subscribeSavedResources } from './savedResourceEvents';
import { workspaceStatusChangedEvent } from './workspaceEvents';

const scope = { projectId: 'proj_live' };
function emit(type: string, target: { projectId: string } = scope) {
  window.dispatchEvent(new CustomEvent(workspaceStatusChangedEvent, { detail: { scope: target, event: { type, project_id: target.projectId } } }));
}
beforeEach(() => { vi.useFakeTimers(); });
afterEach(() => { vi.useRealTimers(); });

describe('saved resource events from the project stream', () => {
  it('matches saves of the same project only', () => {
    const event = (type: string, target = scope) => new CustomEvent(workspaceStatusChangedEvent, { detail: { scope: target, event: { type } } });
    expect(savedResourceEventMatches(event('resource.saved'), scope)).toBe(true);
    expect(savedResourceEventMatches(event('catalog.updated'), scope)).toBe(true);
    expect(savedResourceEventMatches(event('workspace.reset'), scope)).toBe(true);
    expect(savedResourceEventMatches(event('git.commit_queued'), scope)).toBe(false);
    expect(savedResourceEventMatches(event('workspace.snapshot'), scope)).toBe(false);
    expect(savedResourceEventMatches(event('resource.saved', { ...scope, projectId: 'proj_other' }), scope)).toBe(false);
    expect(savedResourceEventMatches(new CustomEvent(workspaceStatusChangedEvent, { detail: null }), scope)).toBe(false);
  });
  it('debounces a burst of saves into one check and ignores other projects', async () => {
    const run = vi.fn(); const subscription = subscribeSavedResources(scope, run);
    try {
      emit('resource.saved', { ...scope, projectId: 'proj_other' }); await vi.advanceTimersByTimeAsync(400); expect(run).not.toHaveBeenCalled();
      emit('resource.saved'); emit('catalog.updated'); emit('git.commit_queued'); await vi.advanceTimersByTimeAsync(400);
      expect(run).toHaveBeenCalledOnce();
    } finally { subscription.stop(); }
  });
  it('retries while the screen reports its own save in flight and stops after unsubscribe', async () => {
    let saving = true; const run = vi.fn(() => saving); const subscription = subscribeSavedResources(scope, run);
    emit('resource.saved'); await vi.advanceTimersByTimeAsync(300); expect(run).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(1000); expect(run).toHaveBeenCalledTimes(2);
    saving = false; await vi.advanceTimersByTimeAsync(1000); expect(run).toHaveBeenCalledTimes(3);
    await vi.advanceTimersByTimeAsync(5000); expect(run).toHaveBeenCalledTimes(3);
    subscription.stop(); emit('resource.saved'); await vi.advanceTimersByTimeAsync(2000); expect(run).toHaveBeenCalledTimes(3);
  });
  it('runs one check at a time and repeats once for saves that arrive during it', async () => {
    let finish: (() => void) | undefined; const run = vi.fn(() => new Promise<void>(resolve => { finish = resolve; }));
    const subscription = subscribeSavedResources(scope, run);
    try {
      emit('resource.saved'); await vi.advanceTimersByTimeAsync(300); expect(run).toHaveBeenCalledTimes(1);
      emit('resource.saved'); await vi.advanceTimersByTimeAsync(300); emit('resource.saved'); await vi.advanceTimersByTimeAsync(300);
      expect(run).toHaveBeenCalledTimes(1);
      finish!(); await vi.advanceTimersByTimeAsync(300); expect(run).toHaveBeenCalledTimes(2);
      finish!(); await vi.advanceTimersByTimeAsync(1000); expect(run).toHaveBeenCalledTimes(2);
    } finally { subscription.stop(); }
  });
  it('keeps listening after a failed check', async () => {
    const run = vi.fn(async () => { throw new Error('offline'); }); const subscription = subscribeSavedResources(scope, run);
    try {
      emit('resource.saved'); await vi.advanceTimersByTimeAsync(300); emit('resource.saved'); await vi.advanceTimersByTimeAsync(300);
      expect(run).toHaveBeenCalledTimes(2);
    } finally { subscription.stop(); }
  });
});
