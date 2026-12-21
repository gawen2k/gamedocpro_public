import { describe, expect, it, vi } from 'vitest';
import { beforeProposalApplyEvent, checkProposalWrite, installProposalGuard, notifyProposalSaved, proposalSavedEvent } from './proposalGuard';
const scope = { projectId: 'proj_' + '1'.repeat(32) }; const id = 'doc_one';
describe('scoped proposal write protection', () => {
  it('blocks the current document input while preserving independent document and project scopes', () => {
    const notice = vi.fn(); const stop = installProposalGuard(scope, id, () => true, notice, vi.fn());
    try { expect(checkProposalWrite(scope, id)).toBe(false); expect(notice).toHaveBeenCalledTimes(1); expect(checkProposalWrite(scope, 'doc_other')).toBe(true); expect(checkProposalWrite({ ...scope, projectId: 'proj_' + '2'.repeat(32) }, id)).toBe(true); expect(notice).toHaveBeenCalledTimes(1); } finally { stop(); }
  });
  it('checks the latest dirty, composition or inflight state and stops listening on disposal', () => {
    let blocked = false; const stop = installProposalGuard(scope, id, () => blocked, vi.fn(), vi.fn()); expect(checkProposalWrite(scope, id)).toBe(true); blocked = true; expect(checkProposalWrite(scope, id)).toBe(false); stop(); expect(checkProposalWrite(scope, id)).toBe(true);
  });
  it('accepts a saved receipt only for the current document and valid operation and ignores malformed or foreign events', () => {
    const refresh = vi.fn(); const stop = installProposalGuard(scope, id, () => false, vi.fn(), refresh);
    try { window.dispatchEvent(new CustomEvent(proposalSavedEvent, { detail: { scope, documentId: id, operationId: '../invalid' } })); notifyProposalSaved(scope, 'doc_other', 'op_other'); window.dispatchEvent(new CustomEvent(beforeProposalApplyEvent, { cancelable: true, detail: { scope: { projectId: '../other' }, documentId: id } })); expect(refresh).not.toHaveBeenCalled(); notifyProposalSaved(scope, id, 'op_saved'); expect(refresh).toHaveBeenCalledTimes(1); } finally { stop(); }
  });
  it('rejects invalid target and receipt identities before publishing guard or saved events', () => {
    expect(() => checkProposalWrite(scope, '../outside')).toThrow('프로젝트와 문서'); expect(() => notifyProposalSaved(scope, id, '../outside')).toThrow('영수증');
  });
});
