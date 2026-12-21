import { ApiError } from './apiError';
import { t } from './i18n';
import { projectRequest } from './project';
import { mutationTicket, type MutationTicket } from './workspace';
import { canonicalHistoryJson, historyHash, validateHistoryBlock, type DocumentHistoryDetail, type HistoryScope } from './documentHistory';
import type { BlockHistoryRevertView, BlockHistoryRevertUnavailable, BlockHistoryRevertPrepareInput, BlockHistoryRevertDecisionInput } from '../../../packages/contracts/http-types';
export type { BlockHistoryRevertView, BlockHistoryRevertUnavailable };
export type BlockHistoryRevertResult = BlockHistoryRevertView | BlockHistoryRevertUnavailable;
export type BlockHistoryRevertTicket = { action: 'prepare'; blockId: string; ticket: MutationTicket<BlockHistoryRevertPrepareInput> } | { action: 'apply' | 'discard'; id: string; blockId: string; ticket: MutationTicket<BlockHistoryRevertDecisionInput> };
export type BlockHistoryRevertHint = { version: 1; scope: HistoryScope; lastId: string | null; pending: BlockHistoryRevertTicket | null };
const oid = /^(?:[a-f0-9]{40}|[a-f0-9]{64})$/; const digest = /^[a-f0-9]{64}$/; const id = /^hrevert_[a-f0-9]{32}$/; const blockId = /^blk_[A-Za-z0-9][A-Za-z0-9_-]*$/; const requestId = /^req_[A-Za-z0-9][A-Za-z0-9_-]*$/;
const encoder = new TextEncoder(); const decoder = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true });
const limits = { max_jobs: 64, max_actions: 32, max_record_bytes: 8388608, max_total_record_bytes: 134217728, max_public_bytes: 1048576, max_document_bytes: 262144, max_block_body_bytes: 65536, max_diff_bytes: 131072 };
const reasons = ['moved_owner', 'unsupported_commit', 'unsupported_change', 'target_missing', 'changed_block', 'unsupported_target', 'ambiguous_references', 'no_change'];
const record = (value: unknown): value is Record<string, unknown> => !!value && typeof value === 'object' && !Array.isArray(value);
const exact = (value: unknown, fields: string[]) => record(value) && Object.keys(value).length === fields.length && fields.every(field => field in value);
const text = (value: unknown, bytes: number): value is string => typeof value === 'string' && encoder.encode(value).length <= bytes;
const equal = (left: unknown, right: unknown) => canonicalHistoryJson(left) === canonicalHistoryJson(right);
const path = (value: unknown): value is string => text(value, 4096) && value.startsWith('docs/') && value.endsWith('.md') && !/[\\\u0000]/.test(value) && value.split('/').every(part => !!part && !part.startsWith('.'));
// A malformed successful mutation response is an unknown outcome, not a rejected write.
const problem = () => new ApiError(t('블록 변경 취소의 고정 대상·원문·검토 영수증을 확인할 수 없습니다. 저장된 변경안을 다시 확인해 주세요.'), 200);
function base(scope: HistoryScope) { if (!/^proj_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(scope.projectId) || !/^doc_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(scope.documentId)) throw problem(); return `/projects/${encodeURIComponent(scope.projectId)}`; }
function project(scope: HistoryScope, value: Record<string, unknown>, expectedBlock?: string) { if (value.project_id !== scope.projectId || value.document_id !== scope.documentId || typeof value.block_id !== 'string' || !blockId.test(value.block_id) || (expectedBlock !== undefined && value.block_id !== expectedBlock)) throw problem(); }
export function blockHistoryRevertReason(reason: string | null) {
  const messages: Record<string, string> = { moved_owner: t('고정 블록의 현재 소유 문서가 바뀌었습니다. 이동한 대상에 자동으로 적용하지 않습니다.'), unsupported_commit: t('최초·병합 커밋은 이 단일 블록 취소 범위에 포함하지 않습니다.'), unsupported_change: t('본문만 바뀐 기존 텍스트 블록 한 개를 선택해 주세요. 추가·삭제·종류·속성·순서·소유 위치 변경은 별도 검토가 필요합니다.'), target_missing: t('현재 저장 원문에서 이 고정 블록을 찾을 수 없습니다.'), changed_block: t('이후에 블록이 변경됐습니다. 현재 내용을 보존하며 최신 상태에서 다시 확인해 주세요.'), unsupported_target: t('지원하는 일반 텍스트 블록의 본문만 취소할 수 있습니다.'), ambiguous_references: t('과거 본문의 참조를 현재 위치에서 안전하게 유지할 수 없습니다. 원문은 보존됩니다.'), no_change: t('현재 본문에 취소할 차이가 없습니다.') };
  return reason && messages[reason] ? messages[reason] : t('고정된 과거 변경과 현재 저장 원문을 확인해 주세요.');
}
export function blockHistoryRevertEligibility(history: DocumentHistoryDetail, selectedId: string): string | null {
  if (history.commit.parent_oids.length !== 1 || history.parent_oid !== history.commit.parent_oids[0]) return 'unsupported_commit';
  const change = history.block_changes.find(item => item.block_id === selectedId);
  if (!change?.before || !change.after || !equal(change.changes, ['body']) || change.before.document_id !== history.document_id || change.after.document_id !== history.document_id || change.before.kind !== 'gd-block' || change.after.kind !== 'gd-block' || !change.before.editable || !change.after.editable || !equal(change.before.attrs, change.after.attrs)) return 'unsupported_change';
  return null;
}
export function blockHistoryRevertPrepareTicket(scope: HistoryScope, history: DocumentHistoryDetail, selectedId: string, currentDigest: string): BlockHistoryRevertTicket {
  base(scope); if (history.project_id !== scope.projectId || history.document_id !== scope.documentId || !blockId.test(selectedId) || blockHistoryRevertEligibility(history, selectedId) || !digest.test(currentDigest)) throw problem();
  return { action: 'prepare', blockId: selectedId, ticket: mutationTicket({ head_oid: history.head_oid, commit_oid: history.commit.commit_oid, block_id: selectedId, expected_document_digest: currentDigest }) };
}
export function blockHistoryRevertDecisionTicket(view: BlockHistoryRevertView, action: 'apply' | 'discard'): BlockHistoryRevertTicket {
  if (!id.test(view.id) || view.status !== 'ready' || view.freshness !== 'current' || view.checkpoint_status !== 'not_started' || !digest.test(view.preview_digest)) throw problem();
  return { action, id: view.id, blockId: view.block_id, ticket: mutationTicket({ expected_preview_digest: view.preview_digest }) };
}
export async function validateBlockHistoryRevert(scope: HistoryScope, value: unknown, expected: { blockId?: string; id?: string; requestId?: string } = {}): Promise<BlockHistoryRevertResult> {
  base(scope); if (!record(value)) throw problem(); project(scope, value, expected.blockId);
  if (value.available === false) {
    if (!exact(value, ['available', 'project_id', 'document_id', 'block_id', 'reason', 'current_location']) || typeof value.reason !== 'string' || !reasons.includes(value.reason)) throw problem();
    if (value.current_location !== null) { if (!exact(value.current_location, ['project_id', 'document_id', 'block_id', 'title', 'path'])) throw problem(); const location = value.current_location as Record<string, unknown>; if (location.project_id !== scope.projectId || location.block_id !== value.block_id || typeof location.document_id !== 'string' || !/^doc_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(location.document_id) || !text(location.title, 4000) || !path(location.path)) throw problem(); }
    return value as unknown as BlockHistoryRevertUnavailable;
  }
  if (!exact(value, ['available', 'id', 'project_id', 'document_id', 'block_id', 'request_id', 'preview_digest', 'revision', 'status', 'freshness', 'created_at', 'finished_at', 'preview', 'checkpoint_status', 'checkpoint', 'receipt', 'error', 'execution', 'limits'])) throw problem();
  const view = value as unknown as BlockHistoryRevertView;
  if (view.available !== true || !id.test(view.id) || (expected.id && view.id !== expected.id) || !requestId.test(view.request_id) || (expected.requestId && view.request_id !== expected.requestId) || !Number.isSafeInteger(view.revision) || view.revision < 1 || view.revision > 1000000 || !['ready', 'applied', 'discarded', 'conflicted'].includes(view.status) || (view.status === 'ready' ? view.freshness !== 'current' && view.freshness !== 'historical' : view.freshness !== (view.status === 'conflicted' ? 'conflicted' : 'historical')) || typeof view.created_at !== 'string' || (view.status === 'ready' ? view.finished_at !== null : typeof view.finished_at !== 'string') || !equal(view.execution, { kind: 'deterministic_block_history_revert', provider: 'none', model_invoked: false, real_cli_blocked: true }) || !equal(view.limits, limits)) throw problem();
  const preview = view.preview;
  if (!exact(preview, ['digest', 'document_id', 'block_id', 'path', 'title', 'head_oid', 'commit_oid', 'parent_oid', 'source_digest', 'projected_source_digest', 'target_digest', 'current_source', 'projected_source', 'current_block', 'before', 'after', 'diff', 'changed_files', 'changed_resources', 'read_count', 'warnings']) || preview.document_id !== scope.documentId || preview.block_id !== view.block_id || preview.digest !== view.preview_digest || !digest.test(preview.digest) || ![preview.source_digest, preview.projected_source_digest, preview.target_digest].every(item => digest.test(item)) || ![preview.head_oid, preview.commit_oid, preview.parent_oid].every(item => oid.test(item)) || !path(preview.path) || !text(preview.title, 4000) || !text(preview.before, 65536) || !text(preview.after, 65536) || preview.before === preview.after || !text(preview.current_source, 262144) || !text(preview.projected_source, 262144) || preview.current_source === preview.projected_source || !text(preview.diff, 131072) || !preview.diff || preview.changed_files !== 1 || preview.changed_resources !== 1 || preview.read_count !== 2 || !Array.isArray(preview.warnings) || preview.warnings.length > 32 || preview.warnings.some(item => typeof item !== 'string')) throw problem();
  const block = await validateHistoryBlock(preview.current_block).catch(() => { throw problem(); }); const raw = encoder.encode(preview.current_source);
  if (block.block_id !== view.block_id || block.document_id !== scope.documentId || block.path !== preview.path || block.kind !== 'gd-block' || !block.editable || block.body !== preview.before || block.digest !== preview.target_digest || decoder.decode(raw.slice(block.start, block.end)) !== block.source || await historyHash(raw) !== preview.source_digest || await historyHash(encoder.encode(preview.projected_source)) !== preview.projected_source_digest) throw problem();
  const replacement = encoder.encode(preview.after); const projected = new Uint8Array(block.body_start + replacement.length + raw.length - block.body_end); projected.set(raw.slice(0, block.body_start)); projected.set(replacement, block.body_start); projected.set(raw.slice(block.body_end), block.body_start + replacement.length); if (decoder.decode(projected) !== preview.projected_source) throw problem();
  if (!['not_started', 'pending', 'recorded'].includes(view.checkpoint_status) || (view.checkpoint_status === 'recorded') !== (view.checkpoint !== null)) throw problem();
  if (view.checkpoint) { const point = view.checkpoint; if (!exact(point, ['initial_head_oid', 'commit_oid', 'document_id', 'path', 'digest', 'committed', 'verified_at']) || point.initial_head_oid !== preview.head_oid || !oid.test(point.commit_oid) || point.document_id !== view.document_id || point.path !== preview.path || point.digest !== preview.source_digest || point.committed !== true || typeof point.verified_at !== 'string') throw problem(); }
  if (view.status === 'applied') { const receipt = view.receipt; if (!receipt || !exact(receipt, ['operation_id', 'generation', 'saved', 'committed', 'synced', 'commit_oid']) || !/^op_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(receipt.operation_id) || !Number.isSafeInteger(receipt.generation) || receipt.generation < 0 || receipt.saved !== true || receipt.synced !== false || typeof receipt.committed !== 'boolean' || (receipt.committed ? typeof receipt.commit_oid !== 'string' || !oid.test(receipt.commit_oid) : receipt.commit_oid !== null)) throw problem(); }
  else if (view.receipt !== null) throw problem();
  if (view.error !== null && (!exact(view.error, ['code', 'message']) || typeof view.error.code !== 'string' || typeof view.error.message !== 'string')) throw problem();
  return view;
}
export async function runBlockHistoryRevertTicket(scope: HistoryScope, input: BlockHistoryRevertTicket, signal?: AbortSignal) {
  const suffix = input.action === 'prepare' ? `/documents/${encodeURIComponent(scope.documentId)}/history-reverts` : `/history-reverts/${input.id}/${input.action}`;
  const value = await validateBlockHistoryRevert(scope, await projectRequest<unknown>(`${base(scope)}${suffix}`, { method: 'POST', key: input.ticket.key, body: input.ticket.body, signal }), { blockId: input.blockId, ...(input.action === 'prepare' ? { requestId: input.ticket.body.request_id } : { id: input.id }) });
  if (value.available) { if (input.action === 'prepare' ? value.preview.head_oid !== input.ticket.body.head_oid || value.preview.commit_oid !== input.ticket.body.commit_oid || value.preview.source_digest !== input.ticket.body.expected_document_digest : value.preview_digest !== input.ticket.body.expected_preview_digest) throw problem(); }
  return value;
}
export async function readBlockHistoryRevert(scope: HistoryScope, expected: { id?: string; requestId?: string; blockId?: string }, signal?: AbortSignal) {
  if (expected.id ? !id.test(expected.id) : !expected.requestId || !requestId.test(expected.requestId)) throw problem();
  const suffix = expected.id ? `/history-reverts/${expected.id}` : `/documents/${encodeURIComponent(scope.documentId)}/history-reverts?request_id=${encodeURIComponent(expected.requestId!)}`;
  const value = await validateBlockHistoryRevert(scope, await projectRequest<unknown>(`${base(scope)}${suffix}`, { signal }), expected); if (!value.available) throw problem(); return value;
}
export function blockHistoryRevertTicketOutcome(ticket: BlockHistoryRevertTicket, value: BlockHistoryRevertView) {
  if (value.block_id !== ticket.blockId) return false;
  return ticket.action === 'prepare' ? value.request_id === ticket.ticket.body.request_id && value.preview.head_oid === ticket.ticket.body.head_oid && value.preview.commit_oid === ticket.ticket.body.commit_oid && value.preview.source_digest === ticket.ticket.body.expected_document_digest : value.id === ticket.id && value.preview_digest === ticket.ticket.body.expected_preview_digest && value.status !== 'ready' && (ticket.action !== 'apply' || value.status !== 'applied' || value.receipt?.saved === true);
}
const hintKey = (scope: HistoryScope) => `gdp.block-history-revert.v1.${scope.projectId}.${scope.documentId}`;
function validTicket(value: unknown): value is BlockHistoryRevertTicket {
  if (!record(value) || !['prepare', 'apply', 'discard'].includes(String(value.action)) || !exact(value, value.action === 'prepare' ? ['action', 'blockId', 'ticket'] : ['action', 'id', 'blockId', 'ticket']) || typeof value.blockId !== 'string' || !blockId.test(value.blockId) || (value.action !== 'prepare' && (typeof value.id !== 'string' || !id.test(value.id))) || !exact(value.ticket, ['key', 'body'])) return false;
  const ticket = value.ticket as Record<string, unknown>; const body = ticket.body; if (typeof ticket.key !== 'string' || !/^[A-Za-z0-9_-]{16,100}$/.test(ticket.key) || !exact(body, value.action === 'prepare' ? ['request_id', 'head_oid', 'commit_oid', 'block_id', 'expected_document_digest'] : ['request_id', 'expected_preview_digest'])) return false;
  const input = body as Record<string, unknown>; if (typeof input.request_id !== 'string' || !requestId.test(input.request_id)) return false;
  return value.action === 'prepare' ? input.block_id === value.blockId && typeof input.head_oid === 'string' && oid.test(input.head_oid) && typeof input.commit_oid === 'string' && oid.test(input.commit_oid) && typeof input.expected_document_digest === 'string' && digest.test(input.expected_document_digest) : typeof input.expected_preview_digest === 'string' && digest.test(input.expected_preview_digest);
}
export function readBlockHistoryRevertHint(scope: HistoryScope): BlockHistoryRevertHint | null {
  base(scope); try { const raw = sessionStorage.getItem(hintKey(scope)); if (!raw) return null; if (raw.length > 4096) throw problem(); const value: unknown = JSON.parse(raw); if (!exact(value, ['version', 'scope', 'lastId', 'pending'])) throw problem(); const item = value as Record<string, unknown>; if (item.version !== 1 || !exact(item.scope, ['projectId', 'documentId']) || !equal(item.scope, scope) || (item.lastId !== null && (typeof item.lastId !== 'string' || !id.test(item.lastId))) || (item.pending !== null && !validTicket(item.pending))) throw problem(); return value as BlockHistoryRevertHint; } catch { throw problem(); }
}
export function saveBlockHistoryRevertHint(scope: HistoryScope, lastId: string | null, pending: BlockHistoryRevertTicket | null) {
  try { if (!lastId && !pending) sessionStorage.removeItem(hintKey(scope)); else sessionStorage.setItem(hintKey(scope), JSON.stringify({ version: 1, scope: { projectId: scope.projectId, documentId: scope.documentId }, lastId, pending } satisfies BlockHistoryRevertHint)); return true; } catch { return false; }
}
