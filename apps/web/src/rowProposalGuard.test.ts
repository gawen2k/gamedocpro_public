import { describe, expect, it, vi } from 'vitest';
import { beforeRowProposalApplyEvent, checkRowProposalWrite, installRowProposalGuard, notifyRowProposalSaved, rowProposalSavedEvent } from './rowProposalGuard';
const scope = { projectId: 'proj_' + '1'.repeat(32) }; const id = 'sheet_one';
describe('fixed sheet row-proposal protection', () => {
  it('blocks every instance of the same sheet while preserving other sheet and project scopes', () => {
    const notice = vi.fn(); const stop = installRowProposalGuard(scope, id, () => true, notice, vi.fn());
    try { expect(checkRowProposalWrite(scope, id)).toBe(false); expect(checkRowProposalWrite(scope, 'sheet_other')).toBe(true); expect(checkRowProposalWrite({ ...scope, projectId: 'proj_' + '2'.repeat(32) }, id)).toBe(true); expect(notice).toHaveBeenCalledTimes(1); } finally { stop(); }
  });
  it('checks latest dirty, composition and uncertain state and removes protection on disposal', () => { let blocked = false; const stop = installRowProposalGuard(scope, id, () => blocked, vi.fn(), vi.fn()); expect(checkRowProposalWrite(scope, id)).toBe(true); blocked = true; expect(checkRowProposalWrite(scope, id)).toBe(false); stop(); expect(checkRowProposalWrite(scope, id)).toBe(true); });
  it('ignores malformed and foreign saved events and refreshes only a verified target receipt', () => {
    const refresh = vi.fn(); const stop = installRowProposalGuard(scope, id, () => false, vi.fn(), refresh);
    try { window.dispatchEvent(new CustomEvent(rowProposalSavedEvent, { detail: { scope, sheetId: id, operationId: '../invalid' } })); notifyRowProposalSaved(scope, 'sheet_other', 'op_other'); window.dispatchEvent(new CustomEvent(beforeRowProposalApplyEvent, { cancelable: true, detail: { scope: { projectId: '../other' }, sheetId: id } })); expect(refresh).not.toHaveBeenCalled(); notifyRowProposalSaved(scope, id, 'op_saved'); expect(refresh).toHaveBeenCalledTimes(1); } finally { stop(); }
  });
  it('rejects invalid target and receipt identities', () => { expect(() => checkRowProposalWrite(scope, '../outside')).toThrow('프로젝트와 시트'); expect(() => notifyRowProposalSaved(scope, id, '../outside')).toThrow('영수증'); });
});
