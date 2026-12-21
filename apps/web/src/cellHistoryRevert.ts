import { ApiError } from './apiError';
import { t } from './i18n';
import { projectRequest } from './project';
import { mutationTicket, workspaceRequest, type MutationTicket } from './workspace';
import { canonicalHistoryJson, historyHash } from './documentHistory';
import { parseSheetHistoryJson, type SheetHistoryDetail, type SheetHistoryScope, type SheetHistoryCellSide } from './sheetHistory';
import type { SheetSchemaView, SheetRowView } from './sheet';
import type { CellHistoryRevertView, CellHistoryRevertUnavailable, CellHistoryRevertPrepareInput, CellHistoryRevertDecisionInput } from '../../../packages/contracts/http-types';

export type { CellHistoryRevertView, CellHistoryRevertUnavailable };
export type CellHistoryRevertResult = CellHistoryRevertView | CellHistoryRevertUnavailable;
export type CellHistoryRevertTicket = { action: 'prepare'; rowId: string; columnId: string; ticket: MutationTicket<CellHistoryRevertPrepareInput> } | { action: 'apply' | 'discard'; id: string; rowId: string; columnId: string; ticket: MutationTicket<CellHistoryRevertDecisionInput> };
export type CellHistoryRevertHint = { version: 1; scope: SheetHistoryScope; lastId: string | null; pending: CellHistoryRevertTicket | null };
const oid = /^(?:[a-f0-9]{40}|[a-f0-9]{64})$/; const digest = /^[a-f0-9]{64}$/; const jobId = /^crevert_[a-f0-9]{32}$/;
const rowId = /^row_[A-Za-z0-9][A-Za-z0-9_-]*$/; const columnId = /^col_[A-Za-z0-9][A-Za-z0-9_-]*$/; const requestId = /^req_[A-Za-z0-9][A-Za-z0-9_-]*$/;
const encoder = new TextEncoder(); const decoder = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true });
export const cellHistoryRevertLimits = { max_jobs: 32, max_actions: 32, max_record_bytes: 33554432, max_total_record_bytes: 268435456, max_public_bytes: 4194304, max_schema_bytes: 262144, max_shard_bytes: 1048576, max_cell_bytes: 65536, max_diff_bytes: 262144 } as const;
const record = (value: unknown): value is Record<string, unknown> => !!value && typeof value === 'object' && !Array.isArray(value);
const exact = (value: unknown, fields: string[]) => record(value) && Object.keys(value).length === fields.length && fields.every(field => Object.hasOwn(value, field));
const text = (value: unknown, bytes: number): value is string => typeof value === 'string' && encoder.encode(value).length <= bytes;
const equal = (left: unknown, right: unknown) => canonicalHistoryJson(left) === canonicalHistoryJson(right);
const hash = (value: unknown) => historyHash(encoder.encode(canonicalHistoryJson(value)));
// A successful but malformed mutation response is an unknown result. Keep its
// original opaque ticket rather than treating it as an unapplied request.
const problem = () => new ApiError(t('셀 변경 취소의 고정 대상·원문·검토 영수증을 확인할 수 없습니다. 저장된 결과를 다시 확인해 주세요.'), 200);
function base(scope: SheetHistoryScope) { if (!/^proj_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(scope.projectId) || !/^sheet_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(scope.sheetId)) throw problem(); return `/projects/${encodeURIComponent(scope.projectId)}`; }
const reasons = ['unsupported_commit', 'unsupported_change', 'target_missing', 'changed_cell', 'unsupported_target', 'no_change'];
function validSide(side: unknown): side is SheetHistoryCellSide {
  if (!exact(side, ['present', 'value', 'column_kind', 'column_label']) || !record(side) || side.present !== true || typeof side.column_kind !== 'string' || !['text', 'integer', 'decimal', 'boolean', 'enum', 'ref', 'asset_ref'].includes(side.column_kind) || !text(side.column_label, 4000)) return false;
  const value = side.value; const kind = side.column_kind;
  if (value !== null && (kind === 'integer' ? typeof value !== 'number' || !Number.isSafeInteger(value) : kind === 'boolean' ? typeof value !== 'boolean' : typeof value !== 'string')) return false;
  return encoder.encode(canonicalHistoryJson(value)).length <= 65536;
}
export function cellHistoryRevertText(value: SheetHistoryCellSide) { if (!value.present) return t('셀 부재'); if (value.value === null) return t('값 없음 (null)'); if (value.value === '') return t('빈 문자열 ("")'); return JSON.stringify(value.value); }
export function cellHistoryRevertReason(reason: string | null) { const messages: Record<string, string> = { unsupported_commit: t('최초·병합 커밋은 이 단일 셀 취소 범위에 포함하지 않습니다.'), unsupported_change: t('기존 행·열의 저장 값만 바뀐 셀을 선택해 주세요. 행·열·타입·제약·보관 상태 변경은 별도 검토가 필요합니다.'), target_missing: t('현재 저장 원문에서 이 고정 행·열을 찾을 수 없습니다.'), changed_cell: t('대상 셀에 이후 변경이 있습니다. 현재 값을 보존하며 최신 상태에서 다시 확인해 주세요.'), unsupported_target: t('현재 편집 가능한 저장 셀만 취소할 수 있습니다. 수식 결과는 저장 값이 아닙니다.'), no_change: t('현재 셀에 취소할 차이가 없습니다.') }; return reason && messages[reason] ? messages[reason] : t('고정된 과거 변경과 현재 저장 원문을 확인해 주세요.'); }
export function cellHistoryRevertEligibility(history: SheetHistoryDetail, selectedRow: string, selectedColumn: string): string | null {
  if (history.commit.parent_oids.length !== 1 || history.parent_oid !== history.commit.parent_oids[0]) return 'unsupported_commit';
  const change = history.cell_changes.find(item => item.row_id === selectedRow && item.column_id === selectedColumn);
  const before = history.before?.columns.find(item => item.column_id === selectedColumn); const after = history.after?.columns.find(item => item.column_id === selectedColumn);
  const oldRow = history.before?.rows.find(item => item.row_id === selectedRow); const nextRow = history.after?.rows.find(item => item.row_id === selectedRow);
  if (!change?.before.present || !change.after.present || !equal(change.changes, ['value']) || !before || !after || !equal(before.definition, after.definition) || !oldRow || !nextRow || oldRow.status !== nextRow.status || oldRow.status === 'archived') return 'unsupported_change';
  if (before.definition.kind === 'formula' || !before.definition.editable) return 'unsupported_target';
  return null;
}
export async function observeCellHistoryRevert(scope: SheetHistoryScope, selectedRow: string, signal?: AbortSignal) {
  base(scope); if (!rowId.test(selectedRow)) throw problem();
  const [schema, row] = await Promise.all([workspaceRequest<SheetSchemaView>(scope, `/sheets/${scope.sheetId}/schema`, { signal }), workspaceRequest<SheetRowView>(scope, `/sheets/${scope.sheetId}/rows/${selectedRow}`, { signal })]);
  if (schema.schema.id !== scope.sheetId || row.sheet_id !== scope.sheetId || row.row.row_id !== selectedRow || row.schema_digest !== schema.digest || !digest.test(schema.digest) || !digest.test(row.digest)) throw problem();
  return { schemaDigest: schema.digest, rowDigest: row.digest };
}
export function cellHistoryRevertPrepareTicket(scope: SheetHistoryScope, history: SheetHistoryDetail, selectedRow: string, selectedColumn: string, schemaDigest: string, rowDigest: string): CellHistoryRevertTicket {
  base(scope); if (history.project_id !== scope.projectId || history.sheet_id !== scope.sheetId || !rowId.test(selectedRow) || !columnId.test(selectedColumn) || cellHistoryRevertEligibility(history, selectedRow, selectedColumn) || !digest.test(schemaDigest) || !digest.test(rowDigest)) throw problem();
  return { action: 'prepare', rowId: selectedRow, columnId: selectedColumn, ticket: mutationTicket({ head_oid: history.head_oid, commit_oid: history.commit.commit_oid, row_id: selectedRow, column_id: selectedColumn, expected_schema_digest: schemaDigest, expected_row_digest: rowDigest }) };
}
export function cellHistoryRevertDecisionTicket(view: CellHistoryRevertView, action: 'apply' | 'discard'): CellHistoryRevertTicket {
  if (!jobId.test(view.id) || view.status !== 'ready' || view.freshness !== 'current' || view.checkpoint_status !== 'not_started' || !digest.test(view.preview_digest)) throw problem();
  return { action, id: view.id, rowId: view.row_id, columnId: view.column_id, ticket: mutationTicket({ expected_preview_digest: view.preview_digest }) };
}

export async function validateCellHistoryRevert(scope: SheetHistoryScope, value: unknown, expected: { rowId?: string; columnId?: string; id?: string; requestId?: string } = {}): Promise<CellHistoryRevertResult> {
  base(scope); try { if (encoder.encode(JSON.stringify(value)).length > cellHistoryRevertLimits.max_public_bytes) throw problem(); } catch { throw problem(); } if (!record(value) || value.project_id !== scope.projectId || value.sheet_id !== scope.sheetId || typeof value.row_id !== 'string' || !rowId.test(value.row_id) || typeof value.column_id !== 'string' || !columnId.test(value.column_id) || expected.rowId && value.row_id !== expected.rowId || expected.columnId && value.column_id !== expected.columnId) throw problem();
  if (value.available === false) { if (!exact(value, ['available', 'project_id', 'sheet_id', 'row_id', 'column_id', 'reason', 'historical_before', 'historical_after', 'current_cell']) || typeof value.reason !== 'string' || !reasons.includes(value.reason)) throw problem();
    if (value.reason === 'changed_cell') { if (![value.historical_before, value.historical_after, value.current_cell].every(validSide) || !validSide(value.current_cell) || !validSide(value.historical_after) || !validSide(value.historical_before) || value.current_cell.column_kind !== value.historical_after.column_kind || value.historical_before.column_kind !== value.historical_after.column_kind || equal(value.current_cell.value, value.historical_after.value) || equal(value.historical_before.value, value.historical_after.value)) throw problem(); }
    else if ([value.historical_before, value.historical_after, value.current_cell].some(side => side !== null)) throw problem();
    return value as unknown as CellHistoryRevertUnavailable;
  }
  if (!exact(value, ['available', 'id', 'project_id', 'sheet_id', 'row_id', 'column_id', 'request_id', 'preview_digest', 'revision', 'status', 'freshness', 'created_at', 'finished_at', 'preview', 'checkpoint_status', 'checkpoint', 'receipt', 'error', 'execution', 'limits'])) throw problem();
  const view = value as unknown as CellHistoryRevertView;
  if (view.available !== true || !jobId.test(view.id) || expected.id && view.id !== expected.id || !requestId.test(view.request_id) || expected.requestId && view.request_id !== expected.requestId || !Number.isSafeInteger(view.revision) || view.revision < 1 || view.revision > 1000000 || !['ready', 'applied', 'discarded', 'conflicted'].includes(view.status) || (view.status === 'ready' ? !['current', 'historical'].includes(view.freshness) : view.freshness !== (view.status === 'conflicted' ? 'conflicted' : 'historical')) || typeof view.created_at !== 'string' || (view.status === 'ready' ? view.finished_at !== null : typeof view.finished_at !== 'string') || !equal(view.limits, cellHistoryRevertLimits) || !equal(view.execution, { kind: 'deterministic_cell_history_revert', provider: 'none', model_invoked: false, real_cli_blocked: true })) throw problem();
  await validatePreview(scope, view);
  if (!['not_started', 'pending', 'recorded'].includes(view.checkpoint_status) || (view.checkpoint_status === 'recorded') !== (view.checkpoint !== null)) throw problem();
  if (view.checkpoint) { const point = view.checkpoint; const files = [{ path: view.preview.schema_path, digest: view.preview.schema_source_digest }, { path: view.preview.shard_path, digest: view.preview.shard_source_digest }].sort((a, b) => a.path < b.path ? -1 : 1); if (!exact(point, ['initial_head_oid', 'commit_oid', 'sheet_id', 'files', 'committed', 'verified_at']) || point.initial_head_oid !== view.preview.head_oid || !oid.test(point.commit_oid) || point.sheet_id !== view.sheet_id || !equal(point.files, files) || point.committed !== true || typeof point.verified_at !== 'string') throw problem(); }
  if (view.status === 'applied') { const receipt = view.receipt; if (!receipt || !exact(receipt, ['operation_id', 'generation', 'saved', 'committed', 'synced', 'commit_oid']) || !/^op_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(receipt.operation_id) || !Number.isSafeInteger(receipt.generation) || receipt.generation < 0 || receipt.saved !== true || receipt.synced !== false || typeof receipt.committed !== 'boolean' || (receipt.committed ? typeof receipt.commit_oid !== 'string' || !oid.test(receipt.commit_oid) : receipt.commit_oid !== null)) throw problem(); } else if (view.receipt !== null) throw problem();
  if (view.error !== null && (!exact(view.error, ['code', 'message']) || typeof view.error.code !== 'string' || typeof view.error.message !== 'string')) throw problem();
  return view;
}

async function validatePreview(scope: SheetHistoryScope, view: CellHistoryRevertView) {
  const preview = view.preview;
  if (!exact(preview, ['digest', 'sheet_id', 'row_id', 'column_id', 'title', 'schema_path', 'shard_path', 'head_oid', 'commit_oid', 'parent_oid', 'schema_digest', 'row_digest', 'schema_source_digest', 'shard_source_digest', 'projected_shard_digest', 'current_schema_source', 'current_shard_source', 'projected_shard_source', 'historical_before', 'historical_after', 'current_cell', 'after', 'value_start', 'value_end', 'diff', 'changed_files', 'changed_resources', 'read_count', 'warnings']) || ![preview.schema_digest, preview.row_digest, preview.schema_source_digest, preview.shard_source_digest, preview.projected_shard_digest].every(item => digest.test(item)) || !text(preview.title, 4000) || preview.schema_path !== `sheets/${scope.sheetId}/schema.json` || preview.shard_path !== `sheets/${scope.sheetId}/rows/${(await historyHash(encoder.encode(view.row_id))).slice(0, 2)}.jsonl` || preview.changed_files !== 1 || preview.changed_resources !== 1 || preview.read_count !== 2 || !Array.isArray(preview.warnings) || preview.warnings.length > 32 || preview.warnings.some(item => typeof item !== 'string') || preview.sheet_id !== scope.sheetId || preview.row_id !== view.row_id || preview.column_id !== view.column_id || preview.digest !== view.preview_digest || !digest.test(preview.digest) || ![preview.head_oid, preview.commit_oid, preview.parent_oid].every(item => oid.test(item)) || !text(preview.current_schema_source, 262144) || !text(preview.current_shard_source, 1048576) || !text(preview.projected_shard_source, 1048576) || preview.current_shard_source === preview.projected_shard_source || !text(preview.diff, 262144) || !preview.diff) throw problem();
  const sides = [preview.historical_before, preview.historical_after, preview.current_cell, preview.after];
  if (!sides.every(validSide)) throw problem();
  if (!equal(preview.current_cell.value, preview.historical_after.value) || preview.current_cell.column_kind !== preview.historical_after.column_kind || preview.after.column_kind !== preview.current_cell.column_kind || !equal(preview.after, preview.historical_before) || equal(preview.current_cell.value, preview.after.value)) throw problem();
  const schema = parseSheetHistoryJson(preview.current_schema_source); if (!record(schema) || schema.id !== scope.sheetId || !Array.isArray(schema.columns) || await hash(schema) !== preview.schema_digest || await historyHash(encoder.encode(preview.current_schema_source)) !== preview.schema_source_digest || await historyHash(encoder.encode(preview.current_shard_source)) !== preview.shard_source_digest || await historyHash(encoder.encode(preview.projected_shard_source)) !== preview.projected_shard_digest) throw problem();
  const column = schema.columns.find(item => record(item) && item.id === view.column_id); if (!record(column) || column.kind !== preview.current_cell.column_kind || column.label !== preview.current_cell.column_label || column.editable !== true || preview.after.value === null && column.nullable !== true) throw problem();
  const rows = preview.current_shard_source.split('\n'); let count = 0;
  const projectedRows: string[] = [];
  for (const line of rows) { if (!line) { projectedRows.push(line); continue; } const row = parseSheetHistoryJson(line); if (!record(row) || !record(row.values)) throw problem(); if (row.row_id !== view.row_id) { projectedRows.push(line); continue; } count++; if (await hash(row) !== preview.row_digest || row.status === 'archived' || !Object.hasOwn(row.values, view.column_id) || !equal(row.values[view.column_id], preview.current_cell.value)) throw problem(); row.values[view.column_id] = preview.after.value; projectedRows.push(canonicalHistoryJson(row)); }
  const projected = projectedRows.join('\n');

  if (count !== 1 || projected !== preview.projected_shard_source) throw problem();
  const source = encoder.encode(preview.current_shard_source); const replacement = encoder.encode(canonicalHistoryJson(preview.after.value)); if (!Number.isSafeInteger(preview.value_start) || !Number.isSafeInteger(preview.value_end) || preview.value_start < 0 || preview.value_end < preview.value_start || preview.value_end > source.length || replacement.length > 65536 || preview.value_end - preview.value_start > 65536 || decoder.decode(source.slice(preview.value_start, preview.value_end)) !== canonicalHistoryJson(preview.current_cell.value)) throw problem(); const bytes = new Uint8Array(preview.value_start + replacement.length + source.length - preview.value_end); bytes.set(source.slice(0, preview.value_start)); bytes.set(replacement, preview.value_start); bytes.set(source.slice(preview.value_end), preview.value_start + replacement.length); if (decoder.decode(bytes) !== preview.projected_shard_source) throw problem();
}

export async function runCellHistoryRevertTicket(scope: SheetHistoryScope, input: CellHistoryRevertTicket, signal?: AbortSignal) {
  const suffix = input.action === 'prepare' ? `/sheets/${encodeURIComponent(scope.sheetId)}/history-reverts` : `/cell-history-reverts/${input.id}/${input.action}`;
  const value = await validateCellHistoryRevert(scope, await projectRequest<unknown>(`${base(scope)}${suffix}`, { method: 'POST', key: input.ticket.key, body: input.ticket.body, signal }), { rowId: input.rowId, columnId: input.columnId, ...(input.action === 'prepare' ? { requestId: input.ticket.body.request_id } : { id: input.id }) });
  if (value.available && (input.action === 'prepare' ? !cellHistoryRevertTicketOutcome(input, value) : value.preview_digest !== input.ticket.body.expected_preview_digest)) throw problem();
  return value;
}
export async function readCellHistoryRevert(scope: SheetHistoryScope, expected: { id?: string; requestId?: string; rowId?: string; columnId?: string }, signal?: AbortSignal) {
  if (expected.id ? !jobId.test(expected.id) : !expected.requestId || !requestId.test(expected.requestId)) throw problem();
  const suffix = expected.id ? `/cell-history-reverts/${expected.id}` : `/sheets/${encodeURIComponent(scope.sheetId)}/history-reverts?request_id=${encodeURIComponent(expected.requestId!)}`;
  const value = await validateCellHistoryRevert(scope, await projectRequest<unknown>(`${base(scope)}${suffix}`, { signal }), expected); if (!value.available) throw problem(); return value;
}
export function cellHistoryRevertTicketOutcome(ticket: CellHistoryRevertTicket, value: CellHistoryRevertView) {
  if (value.row_id !== ticket.rowId || value.column_id !== ticket.columnId) return false;
  return ticket.action === 'prepare' ? value.request_id === ticket.ticket.body.request_id && value.preview.head_oid === ticket.ticket.body.head_oid && value.preview.commit_oid === ticket.ticket.body.commit_oid && value.preview.schema_digest === ticket.ticket.body.expected_schema_digest && value.preview.row_digest === ticket.ticket.body.expected_row_digest : value.id === ticket.id && value.preview_digest === ticket.ticket.body.expected_preview_digest && value.status !== 'ready';
}
const hintKey = (scope: SheetHistoryScope) => `gdp.cell-history-revert.v1.${scope.projectId}.${scope.sheetId}`;
function validTicket(value: unknown): value is CellHistoryRevertTicket {
  if (!record(value) || !['prepare', 'apply', 'discard'].includes(String(value.action)) || !exact(value, value.action === 'prepare' ? ['action', 'rowId', 'columnId', 'ticket'] : ['action', 'id', 'rowId', 'columnId', 'ticket']) || typeof value.rowId !== 'string' || !rowId.test(value.rowId) || typeof value.columnId !== 'string' || !columnId.test(value.columnId) || value.action !== 'prepare' && (typeof value.id !== 'string' || !jobId.test(value.id)) || !exact(value.ticket, ['key', 'body'])) return false;
  const ticket = value.ticket as Record<string, unknown>; const body = ticket.body; if (typeof ticket.key !== 'string' || !/^[A-Za-z0-9_-]{16,100}$/.test(ticket.key) || !exact(body, value.action === 'prepare' ? ['request_id', 'head_oid', 'commit_oid', 'row_id', 'column_id', 'expected_schema_digest', 'expected_row_digest'] : ['request_id', 'expected_preview_digest'])) return false;
  const input = body as Record<string, unknown>; if (typeof input.request_id !== 'string' || !requestId.test(input.request_id)) return false;
  return value.action === 'prepare' ? input.row_id === value.rowId && input.column_id === value.columnId && typeof input.head_oid === 'string' && oid.test(input.head_oid) && typeof input.commit_oid === 'string' && oid.test(input.commit_oid) && typeof input.expected_schema_digest === 'string' && digest.test(input.expected_schema_digest) && typeof input.expected_row_digest === 'string' && digest.test(input.expected_row_digest) : typeof input.expected_preview_digest === 'string' && digest.test(input.expected_preview_digest);
}
export function readCellHistoryRevertHint(scope: SheetHistoryScope): CellHistoryRevertHint | null {
  base(scope); try { const raw = sessionStorage.getItem(hintKey(scope)); if (!raw) return null; if (raw.length > 4096) throw problem(); const value: unknown = JSON.parse(raw); if (!exact(value, ['version', 'scope', 'lastId', 'pending'])) throw problem(); const item = value as Record<string, unknown>; if (item.version !== 1 || !exact(item.scope, ['projectId', 'sheetId']) || !equal(item.scope, scope) || item.lastId !== null && (typeof item.lastId !== 'string' || !jobId.test(item.lastId)) || item.pending !== null && !validTicket(item.pending)) throw problem(); return value as CellHistoryRevertHint; } catch { throw problem(); }
}
export function saveCellHistoryRevertHint(scope: SheetHistoryScope, lastId: string | null, pending: CellHistoryRevertTicket | null) {
  try { if (!lastId && !pending) sessionStorage.removeItem(hintKey(scope)); else sessionStorage.setItem(hintKey(scope), JSON.stringify({ version: 1, scope: { projectId: scope.projectId, sheetId: scope.sheetId }, lastId, pending } satisfies CellHistoryRevertHint)); return true; } catch { return false; }
}
