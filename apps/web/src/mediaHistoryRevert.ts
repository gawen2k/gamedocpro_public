import { ApiError } from './apiError';
import { t } from './i18n';
import { projectRequest } from './project';
import { mutationTicket, type MutationTicket } from './workspace';
import { canonicalHistoryJson, historyHash, sameFolder, validateHistoryBlock } from './documentHistory';
import { validateAssetHistoryVersion, type AssetHistoryDetail, type AssetHistoryScope } from './assetHistory';
import type { MediaHistoryRevertView, MediaHistoryRevertUnavailable, MediaHistoryRevertPrepareInput, MediaHistoryRevertDecisionInput } from '../../../packages/contracts/http-types';
export type { MediaHistoryRevertView, MediaHistoryRevertUnavailable };
export type MediaHistoryRevertResult = MediaHistoryRevertView | MediaHistoryRevertUnavailable;
export type MediaHistoryRevertTicket = { action: 'prepare'; documentId: string; blockId: string; ticket: MutationTicket<MediaHistoryRevertPrepareInput> } | { action: 'apply' | 'discard'; id: string; documentId: string; blockId: string; ticket: MutationTicket<MediaHistoryRevertDecisionInput> };
export type MediaHistoryRevertHint = { version: 1; scope: AssetHistoryScope; lastId: string | null; documentId: string | null; pending: MediaHistoryRevertTicket | null };
const oid = /^(?:[a-f0-9]{40}|[a-f0-9]{64})$/; const digest = /^[a-f0-9]{64}$/; const id = /^mrevert_[a-f0-9]{32}$/; const blockId = /^blk_[A-Za-z0-9][A-Za-z0-9_-]*$/; const requestId = /^req_[A-Za-z0-9][A-Za-z0-9_-]*$/;
const encoder = new TextEncoder(); const decoder = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true });
const limits = { max_jobs: 64, max_actions: 32, max_record_bytes: 8388608, max_total_record_bytes: 134217728, max_public_bytes: 2097152, max_document_bytes: 262144, max_block_body_bytes: 65536, max_diff_bytes: 131072 };
const reasons = ['asset_missing', 'asset_changed', 'content_unavailable', 'moved_owner', 'unsupported_commit', 'unsupported_change', 'target_missing', 'changed_block', 'unsupported_target', 'no_change'];
const record = (value: unknown): value is Record<string, unknown> => !!value && typeof value === 'object' && !Array.isArray(value);
const exact = (value: unknown, fields: string[]): value is Record<string, unknown> => record(value) && Object.keys(value).length === fields.length && fields.every(field => field in value);
const text = (value: unknown, bytes: number): value is string => typeof value === 'string' && encoder.encode(value).length <= bytes;
const equal = (left: unknown, right: unknown) => canonicalHistoryJson(left) === canonicalHistoryJson(right);
const path = (value: unknown): value is string => text(value, 4096) && value.startsWith('docs/') && value.endsWith('.md') && !/[\\\u0000]/.test(value) && value.split('/').every(part => !!part && !part.startsWith('.'));
function validAsset(value: unknown): boolean {
  if (!exact(value, ['format_version', 'id', 'kind', 'module', 'status', 'title', 'description', 'description_status', 'tags', 'source_capture_id', 'blob', 'original_filename'])) return false;
  const asset = value as Record<string, unknown>;
  return asset.format_version === 1 && typeof asset.id === 'string' && /^asset_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(asset.id) && ['image', 'audio', 'video', 'file'].includes(String(asset.kind)) && typeof asset.module === 'string' && ['idea', 'draft', 'review', 'approved', 'archived'].includes(String(asset.status)) && typeof asset.title === 'string' && typeof asset.description === 'string' && ['provided', 'missing', 'needs_review'].includes(String(asset.description_status)) && (asset.description_status !== 'missing' || asset.description === '') && Array.isArray(asset.tags) && asset.tags.every(tag => typeof tag === 'string') && (asset.source_capture_id === null || typeof asset.source_capture_id === 'string' && /^capture_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(asset.source_capture_id)) && (asset.original_filename === null || typeof asset.original_filename === 'string') && exact(asset.blob, ['sha256', 'extension', 'mime_type', 'size_bytes']) && typeof asset.blob.sha256 === 'string' && digest.test(asset.blob.sha256) && typeof asset.blob.extension === 'string' && /^[a-z0-9]{1,10}$/.test(asset.blob.extension) && text(asset.blob.mime_type, 1024) && typeof asset.blob.size_bytes === 'number' && Number.isSafeInteger(asset.blob.size_bytes) && asset.blob.size_bytes >= 0 && asset.blob.size_bytes <= 134217728;
}
// A malformed successful mutation response is an unknown outcome, not a rejected write.
const problem = () => new ApiError(t('미디어 교체 취소의 고정 대상·원문·검토 영수증을 확인할 수 없습니다. 저장된 변경안을 다시 확인해 주세요.'), 200);
function base(scope: AssetHistoryScope) { if (!/^proj_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(scope.projectId) || !/^asset_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(scope.assetId)) throw problem(); return `/projects/${encodeURIComponent(scope.projectId)}`; }
function project(scope: AssetHistoryScope, value: Record<string, unknown>, expectedBlock?: string) { if (value.project_id !== scope.projectId || typeof value.document_id !== 'string' || !/^doc_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(value.document_id) || value.asset_id !== scope.assetId || typeof value.block_id !== 'string' || !blockId.test(value.block_id) || (expectedBlock !== undefined && value.block_id !== expectedBlock)) throw problem(); }
export function mediaHistoryRevertReason(reason: string | null) {
  const messages: Record<string, string> = { moved_owner: t('고정 미디어 블록의 현재 소유 문서가 바뀌었습니다. 이동한 위치에 자동 적용하지 않습니다.'), unsupported_commit: t('최초·병합 커밋은 이 위치의 미디어 교체 취소 범위에 포함하지 않습니다.'), unsupported_change: t('같은 문서의 기존 gd-media 블록에서 asset 참조만 A→B로 바꾼 교체를 선택해 주세요.'), target_missing: t('현재 문서에서 고정 미디어 블록을 찾을 수 없습니다.'), changed_block: t('이후 이 미디어 위치가 다시 변경됐습니다. 현재 참조를 보존합니다.'), unsupported_target: t('문서의 gd-media 직접 참조 한 개만 지원합니다.'), no_change: t('현재 위치에 취소할 차이가 없습니다.'), asset_missing: t('과거 또는 현재 미디어 metadata를 확인할 수 없습니다.'), asset_changed: t('복원할 미디어의 현재 metadata가 검토 이후 변경됐습니다.'), content_unavailable: t('과거 또는 현재 파일의 실제 크기·해시 무결성을 검증할 수 없습니다.') };
  return reason && messages[reason] ? messages[reason] : t('고정된 교체 위치와 현재 저장 원문을 확인해 주세요.');
}
export function mediaHistoryRevertEligibility(history: AssetHistoryDetail, selectedId: string): string | null {
  if (history.commit.parent_oids.length !== 1 || history.parent_oid !== history.commit.parent_oids[0]) return 'unsupported_commit';
  const change = history.reference_changes.find(item => item.block_id === selectedId);
  if (!change?.before || !change.after || !equal(change.changes, ['replaced']) || change.before.document_id !== change.after.document_id || !sameFolder(change.before.path, change.after.path) || change.before.block.kind !== 'gd-media' || change.after.block.kind !== 'gd-media' || change.before.asset_id === change.after.asset_id) return 'unsupported_change';
  return null;
}
export function mediaHistoryRevertPrepareTicket(scope: AssetHistoryScope, history: AssetHistoryDetail, selectedId: string, currentDigest: string): MediaHistoryRevertTicket {
  base(scope); if (history.project_id !== scope.projectId || history.asset_id !== scope.assetId || !blockId.test(selectedId) || mediaHistoryRevertEligibility(history, selectedId) || !digest.test(currentDigest)) throw problem();
  const documentId = history.reference_changes.find(item => item.block_id === selectedId)!.after!.document_id;
  return { action: 'prepare', documentId, blockId: selectedId, ticket: mutationTicket({ head_oid: history.head_oid, commit_oid: history.commit.commit_oid, asset_id: scope.assetId, block_id: selectedId, expected_document_digest: currentDigest }) };
}
export function mediaHistoryRevertDecisionTicket(view: MediaHistoryRevertView, action: 'apply' | 'discard'): MediaHistoryRevertTicket {
  if (!id.test(view.id) || view.status !== 'ready' || view.freshness !== 'current' || view.checkpoint_status !== 'not_started' || !digest.test(view.preview_digest)) throw problem();
  return { action, id: view.id, documentId: view.document_id, blockId: view.block_id, ticket: mutationTicket({ expected_preview_digest: view.preview_digest }) };
}
export async function validateMediaHistoryRevert(scope: AssetHistoryScope, value: unknown, expected: { documentId?: string; blockId?: string; id?: string; requestId?: string } = {}): Promise<MediaHistoryRevertResult> {
  base(scope); if (!record(value) || encoder.encode(JSON.stringify(value)).length > limits.max_public_bytes) throw problem(); project(scope, value, expected.blockId); if ('documentId' in expected && expected.documentId && value.document_id !== expected.documentId) throw problem();
  if (value.available === false) {
    if (!exact(value, ['available', 'project_id', 'document_id', 'asset_id', 'block_id', 'reason', 'current_location']) || typeof value.reason !== 'string' || !reasons.includes(value.reason)) throw problem();
    if (value.current_location !== null) { if (!exact(value.current_location, ['project_id', 'document_id', 'block_id', 'title', 'path'])) throw problem(); const location = value.current_location as Record<string, unknown>; if (location.project_id !== scope.projectId || location.block_id !== value.block_id || typeof location.document_id !== 'string' || !/^doc_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(location.document_id) || !text(location.title, 4000) || !path(location.path)) throw problem(); }
    return value as unknown as MediaHistoryRevertUnavailable;
  }
  if (!exact(value, ['available', 'id', 'project_id', 'document_id', 'asset_id', 'block_id', 'request_id', 'preview_digest', 'revision', 'status', 'freshness', 'created_at', 'finished_at', 'preview', 'checkpoint_status', 'checkpoint', 'receipt', 'error', 'execution', 'limits'])) throw problem();
  const view = value as unknown as MediaHistoryRevertView;
  if (view.available !== true || !id.test(view.id) || (expected.id && view.id !== expected.id) || !requestId.test(view.request_id) || (expected.requestId && view.request_id !== expected.requestId) || !Number.isSafeInteger(view.revision) || view.revision < 1 || view.revision > 1000000 || !['ready', 'applied', 'discarded', 'conflicted'].includes(view.status) || (view.status === 'ready' ? view.freshness !== 'current' && view.freshness !== 'historical' : view.freshness !== (view.status === 'conflicted' ? 'conflicted' : 'historical')) || typeof view.created_at !== 'string' || (view.status === 'ready' ? view.finished_at !== null : typeof view.finished_at !== 'string') || !equal(view.execution, { kind: 'deterministic_media_history_revert', provider: 'none', model_invoked: false, real_cli_blocked: true }) || !equal(view.limits, limits)) throw problem();
  const preview = view.preview;
  if (!exact(preview, ['digest', 'document_id', 'block_id', 'path', 'title', 'head_oid', 'commit_oid', 'parent_oid', 'source_digest', 'projected_source_digest', 'target_digest', 'current_source', 'projected_source', 'current_block', 'before', 'after', 'diff', 'changed_files', 'changed_resources', 'read_count', 'warnings', 'source_asset_id', 'target_asset_id', 'historical_before_asset', 'historical_after_asset', 'target_asset', 'target_asset_digest', 'source_asset', 'source_asset_digest']) || preview.document_id !== view.document_id || preview.block_id !== view.block_id || preview.digest !== view.preview_digest || !digest.test(preview.digest) || ![preview.source_digest, preview.projected_source_digest, preview.target_digest].every(item => digest.test(item)) || ![preview.head_oid, preview.commit_oid, preview.parent_oid].every(item => oid.test(item)) || !path(preview.path) || !text(preview.title, 4000) || !text(preview.before, 65536) || !text(preview.after, 65536) || preview.before === preview.after || !text(preview.current_source, 262144) || !text(preview.projected_source, 262144) || preview.current_source === preview.projected_source || !text(preview.diff, 131072) || !preview.diff || preview.changed_files !== 1 || preview.changed_resources !== 1 || preview.read_count !== 4 || !Array.isArray(preview.warnings) || preview.warnings.length > 32 || preview.warnings.some(item => typeof item !== 'string')) throw problem();
  const block = await validateHistoryBlock(preview.current_block).catch(() => { throw problem(); }); const raw = encoder.encode(preview.current_source);
  if (block.block_id !== view.block_id || block.document_id !== view.document_id || block.path !== preview.path || block.kind !== 'gd-media' || block.source !== preview.before || block.digest !== preview.target_digest || decoder.decode(raw.slice(block.start, block.end)) !== block.source || await historyHash(raw) !== preview.source_digest || await historyHash(encoder.encode(preview.projected_source)) !== preview.projected_source_digest) throw problem();
  const replacement = encoder.encode(preview.after); const projected = new Uint8Array(block.start + replacement.length + raw.length - block.end); projected.set(raw.slice(0, block.start)); projected.set(replacement, block.start); projected.set(raw.slice(block.end), block.start + replacement.length); if (decoder.decode(projected) !== preview.projected_source) throw problem();
  if (!validAsset(preview.target_asset) || !validAsset(preview.source_asset)) throw problem();
  const old = await validateAssetHistoryVersion(preview.historical_before_asset).catch(() => { throw problem(); }); const next = await validateAssetHistoryVersion(preview.historical_after_asset).catch(() => { throw problem(); });
  if (!old || !next || old.asset_id !== preview.target_asset_id || next.asset_id !== preview.source_asset_id || old.asset_id === next.asset_id || block.attrs.asset !== next.asset_id || ![old.asset_id, next.asset_id].includes(scope.assetId) || !digest.test(preview.target_asset_digest) || !digest.test(preview.source_asset_digest) || preview.target_asset.id !== old.asset_id || preview.source_asset.id !== next.asset_id || preview.target_asset.kind !== old.asset.kind || !equal(preview.target_asset.blob, old.asset.blob) || !equal(preview.source_asset.blob, next.asset.blob)) throw problem();
  const openingEnd = block.source.indexOf('\n');
  const opening = block.source.slice(0, openingEnd);
  const start = opening.indexOf('{') + 1;
  const attributes = opening.slice(start, opening.lastIndexOf('}'));
  const tokens = attributes.matchAll(/(?:[^ \t\r\n"'\\]|\\.|"(?:\\.|[^"\\])*"|'[^']*')+/g);
  const asset = [...tokens].filter(token => token[0].startsWith('asset='));
  if (asset.length !== 1) throw problem();
  const position = start + asset[0].index!;
  const rewritten = block.source.slice(0, position) + 'asset=' + JSON.stringify(old.asset_id) + block.source.slice(position + asset[0][0].length);
  if (preview.after !== rewritten) throw problem();
  if (!['not_started', 'pending', 'recorded'].includes(view.checkpoint_status) || (view.checkpoint_status === 'recorded') !== (view.checkpoint !== null)) throw problem();
  if (view.checkpoint) { const point = view.checkpoint; if (!exact(point, ['initial_head_oid', 'commit_oid', 'document_id', 'path', 'digest', 'committed', 'verified_at']) || point.initial_head_oid !== preview.head_oid || !oid.test(point.commit_oid) || point.document_id !== view.document_id || point.path !== preview.path || point.digest !== preview.source_digest || point.committed !== true || typeof point.verified_at !== 'string') throw problem(); }
  if (view.status === 'applied') { const receipt = view.receipt; if (!receipt || !exact(receipt, ['operation_id', 'generation', 'saved', 'committed', 'synced', 'commit_oid']) || !/^op_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(receipt.operation_id) || !Number.isSafeInteger(receipt.generation) || receipt.generation < 0 || receipt.saved !== true || receipt.synced !== false || typeof receipt.committed !== 'boolean' || (receipt.committed ? typeof receipt.commit_oid !== 'string' || !oid.test(receipt.commit_oid) : receipt.commit_oid !== null)) throw problem(); }
  else if (view.receipt !== null) throw problem();
  if (view.error !== null && (!exact(view.error, ['code', 'message']) || typeof view.error.code !== 'string' || typeof view.error.message !== 'string')) throw problem();
  return view;
}
export async function runMediaHistoryRevertTicket(scope: AssetHistoryScope, input: MediaHistoryRevertTicket, signal?: AbortSignal) {
  const suffix = input.action === 'prepare' ? `/documents/${encodeURIComponent(input.documentId)}/media-history-reverts` : `/media-history-reverts/${input.id}/${input.action}`;
  const value = await validateMediaHistoryRevert(scope, await projectRequest<unknown>(`${base(scope)}${suffix}`, { method: 'POST', key: input.ticket.key, body: input.ticket.body, signal }), { documentId: input.documentId, blockId: input.blockId, ...(input.action === 'prepare' ? { requestId: input.ticket.body.request_id } : { id: input.id }) });
  if (value.available) { if (input.action === 'prepare' ? value.preview.head_oid !== input.ticket.body.head_oid || value.preview.commit_oid !== input.ticket.body.commit_oid || value.preview.source_digest !== input.ticket.body.expected_document_digest : value.preview_digest !== input.ticket.body.expected_preview_digest) throw problem(); }
  return value;
}
export async function readMediaHistoryRevert(scope: AssetHistoryScope, expected: { id?: string; documentId?: string; requestId?: string; blockId?: string }, signal?: AbortSignal) {
  if (expected.id ? !id.test(expected.id) : !expected.documentId || !/^doc_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(expected.documentId) || !expected.requestId || !requestId.test(expected.requestId)) throw problem();
  const suffix = expected.id ? `/media-history-reverts/${expected.id}` : `/documents/${encodeURIComponent(expected.documentId!)}/media-history-reverts?request_id=${encodeURIComponent(expected.requestId!)}`;
  const value = await validateMediaHistoryRevert(scope, await projectRequest<unknown>(`${base(scope)}${suffix}`, { signal }), expected); if (!value.available) throw problem(); return value;
}
export function mediaHistoryRevertTicketOutcome(ticket: MediaHistoryRevertTicket, value: MediaHistoryRevertView) {
  if (value.document_id !== ticket.documentId || value.block_id !== ticket.blockId) return false;
  return ticket.action === 'prepare' ? value.request_id === ticket.ticket.body.request_id && value.preview.head_oid === ticket.ticket.body.head_oid && value.preview.commit_oid === ticket.ticket.body.commit_oid && value.preview.source_digest === ticket.ticket.body.expected_document_digest : value.id === ticket.id && value.preview_digest === ticket.ticket.body.expected_preview_digest && value.status !== 'ready' && (ticket.action !== 'apply' || value.status !== 'applied' || value.receipt?.saved === true);
}
const hintKey = (scope: AssetHistoryScope) => `gdp.media-history-revert.v1.${scope.projectId}.${scope.assetId}`;
function validTicket(value: unknown): value is MediaHistoryRevertTicket {
  if (!record(value) || !['prepare', 'apply', 'discard'].includes(String(value.action)) || !exact(value, value.action === 'prepare' ? ['action', 'documentId', 'blockId', 'ticket'] : ['action', 'id', 'documentId', 'blockId', 'ticket']) || typeof value.documentId !== 'string' || !/^doc_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(value.documentId) || typeof value.blockId !== 'string' || !blockId.test(value.blockId) || (value.action !== 'prepare' && (typeof value.id !== 'string' || !id.test(value.id))) || !exact(value.ticket, ['key', 'body'])) return false;
  const ticket = value.ticket as Record<string, unknown>; const body = ticket.body; if (typeof ticket.key !== 'string' || !/^[A-Za-z0-9_-]{16,100}$/.test(ticket.key) || !exact(body, value.action === 'prepare' ? ['request_id', 'head_oid', 'commit_oid', 'asset_id', 'block_id', 'expected_document_digest'] : ['request_id', 'expected_preview_digest'])) return false;
  const input = body as Record<string, unknown>; if (typeof input.request_id !== 'string' || !requestId.test(input.request_id)) return false;
  return value.action === 'prepare' ? typeof input.asset_id === 'string' && /^asset_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(input.asset_id) && input.block_id === value.blockId && typeof input.head_oid === 'string' && oid.test(input.head_oid) && typeof input.commit_oid === 'string' && oid.test(input.commit_oid) && typeof input.expected_document_digest === 'string' && digest.test(input.expected_document_digest) : typeof input.expected_preview_digest === 'string' && digest.test(input.expected_preview_digest);
}
export function readMediaHistoryRevertHint(scope: AssetHistoryScope): MediaHistoryRevertHint | null {
  base(scope); try { const raw = sessionStorage.getItem(hintKey(scope)); if (!raw) return null; if (raw.length > 4096) throw problem(); const value: unknown = JSON.parse(raw); if (!exact(value, ['version', 'scope', 'lastId', 'documentId', 'pending'])) throw problem(); const item = value as Record<string, unknown>; if (item.version !== 1 || !exact(item.scope, ['projectId', 'assetId']) || !equal(item.scope, scope) || (item.lastId !== null && (typeof item.lastId !== 'string' || !id.test(item.lastId))) || (item.documentId !== null && (typeof item.documentId !== 'string' || !/^doc_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(item.documentId))) || (item.lastId !== null && item.documentId === null) || (item.pending !== null && (!validTicket(item.pending) || item.pending.action === 'prepare' && item.pending.ticket.body.asset_id !== scope.assetId))) throw problem(); return value as MediaHistoryRevertHint; } catch { throw problem(); }
}
export function saveMediaHistoryRevertHint(scope: AssetHistoryScope, lastId: string | null, pending: MediaHistoryRevertTicket | null, documentId: string | null) {
  try { if (!lastId && !pending) sessionStorage.removeItem(hintKey(scope)); else sessionStorage.setItem(hintKey(scope), JSON.stringify({ version: 1, scope: { projectId: scope.projectId, assetId: scope.assetId }, lastId, documentId, pending } satisfies MediaHistoryRevertHint)); return true; } catch { return false; }
}

export async function readMediaHistoryRevertObservation(scope: Pick<AssetHistoryScope, 'projectId'>, documentId: string, signal?: AbortSignal): Promise<string> {
  if (!/^proj_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(scope.projectId) || !/^doc_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(documentId)) throw problem();
  const value = await projectRequest<unknown>(`/projects/${encodeURIComponent(scope.projectId)}/documents/${encodeURIComponent(documentId)}/media-history-reverts/observation`, { signal });
  if (!exact(value, ['project_id', 'document_id', 'digest']) || value.project_id !== scope.projectId || value.document_id !== documentId || typeof value.digest !== 'string' || !digest.test(value.digest)) throw problem();
  return value.digest;
}
