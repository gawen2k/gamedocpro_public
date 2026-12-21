import { describe, expect, it, vi } from 'vitest';
import { beforeDocumentCreateEvent, checkDocumentCreate, documentCreatedEvent, installDocumentCreateGuard, notifyDocumentCreated } from './documentCreateGuard';
const scope = { projectId: 'proj_one' };
describe('project scoped document creation protection', () => {
  it('protects only the owning project', () => {
    const stop = installDocumentCreateGuard(scope, () => true, vi.fn(), vi.fn());
    try { expect(checkDocumentCreate(scope)).toBe(false); expect(checkDocumentCreate({ ...scope, projectId: 'proj_other' })).toBe(true); } finally { stop(); }
  });
  it('checks the latest inflight or composition state and removes listeners on disposal', () => {
    let blocked = false; const rejected = vi.fn(); const stop = installDocumentCreateGuard(scope, () => blocked, rejected, vi.fn()); expect(checkDocumentCreate(scope)).toBe(true); blocked = true; expect(checkDocumentCreate(scope)).toBe(false); expect(rejected).toHaveBeenCalledOnce(); stop(); expect(checkDocumentCreate(scope)).toBe(true);
  });
  it('accepts a created receipt for the owning project without assigning an existing editor target', () => {
    const created = vi.fn(); const operation = vi.fn(); const stop = installDocumentCreateGuard(scope, () => false, vi.fn(), created); window.addEventListener('gdp:operation-saved', operation);
    try { notifyDocumentCreated(scope, 'doc_new', 'op_new'); expect(created).toHaveBeenCalledOnce(); expect(operation).toHaveBeenCalledOnce(); notifyDocumentCreated({ ...scope, projectId: 'proj_other' }, 'doc_foreign', 'op_foreign'); expect(created).toHaveBeenCalledOnce(); } finally { stop(); window.removeEventListener('gdp:operation-saved', operation); }
  });
  it('ignores malformed event identities and rejects invalid publications before dispatch', () => {
    const created = vi.fn(); const blocked = vi.fn(); const stop = installDocumentCreateGuard(scope, () => true, blocked, created);
    try { window.dispatchEvent(new CustomEvent(beforeDocumentCreateEvent, { cancelable: true, detail: { scope: { projectId: '../other' } } })); window.dispatchEvent(new CustomEvent(documentCreatedEvent, { detail: { scope, documentId: 'doc_new', operationId: '../op' } })); expect(created).not.toHaveBeenCalled(); expect(blocked).not.toHaveBeenCalled(); expect(() => notifyDocumentCreated(scope, '../doc', 'op_new')).toThrow(); expect(() => checkDocumentCreate({ ...scope, projectId: '../other' })).toThrow(); } finally { stop(); }
  });
});
