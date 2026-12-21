import { createHash } from 'node:crypto';
import type { SheetImportSourceView, SheetImportTargets, SheetImportView } from './sheetImport';
export const scope = { projectId: 'proj_import' };
export const sourceId = 'isource_' + '1'.repeat(32); export const reviewId = 'simport_' + '2'.repeat(32);
export const rawBytes = new TextEncoder().encode('\ufeff"코드","코드"\r\n"001","=SUM(A1)"\r\n');
export const sha256 = createHash('sha256').update(rawBytes).digest('hex');
export const previewDigest = 'a'.repeat(64);
export function sourceView(patch: Partial<SheetImportSourceView> = {}): SheetImportSourceView {
  return { format_version: 1, id: sourceId, project_id: scope.projectId, storage_mode: 'local', request_id: 'req_source', kind: 'csv', sha256, size_bytes: rawBytes.length, created_at: '2026-10-15T00:00:00Z', preview: { row_count: 1, column_count: 2, headers: ['코드', '코드'], rows: [['001', '=SUM(A1)']], samples_truncated: false, errors: [], error_count: 0, manifest_project_id: null, manifest_sheet_id: null }, ...patch };
}
export const constraints = { minimum: null, maximum: null, scale: null, rounding: null, enum_values: null, unique: false, ref_kind: null };
export function targetViews(): SheetImportTargets { return { project_id: scope.projectId, storage_mode: 'local', targets: [{ sheet_id: 'sheet_target', title: '기존 시트', columns: ['col_code', 'col_text'].map(id => ({ id, label: '코드', kind: 'text', nullable: true, editable: true, constraints })) }], truncated: false }; }
export function importView(patch: Partial<SheetImportView> = {}): SheetImportView {
  return { format_version: 1, id: reviewId, project_id: scope.projectId, request_id: 'req_prepare', source_id: sourceId, source_sha256: sha256, source_kind: 'csv', mode: 'new', sheet_id: 'sheet_created', target_title: '새 기획 시트', status: 'ready', preview_digest: previewDigest, preview: { digest: previewDigest, counts: { source_rows: 1, source_columns: 2, inserted_rows: 1, changed_rows: 0, changed_cells: 2, unchanged_rows: 0, error_count: 0 }, errors: [], errors_truncated: false, cells: [{ row_number: 2, row_id: 'row_new', column_id: 'col_code', before_present: false, before: null, after: '001', truncated: false }, { row_number: 2, row_id: 'row_new', column_id: 'col_text', before_present: false, before: null, after: '=SUM(A1)', truncated: false }], cells_truncated: false, mapped_column_ids: ['col_code', 'col_text'], read_digest: 'b'.repeat(64), head_oid: 'c'.repeat(40) }, created_at: '2026-10-15T00:00:00Z', finished_at: null, revision: 1, checkpoint_status: 'not_started', checkpoint: null, receipt: null, error: null, ...patch };
}
// ADR 0111: an applied import is saved and stays uncommitted until the user commits it.
export function appliedView(committed = false): SheetImportView {
  return importView({ status: 'applied', finished_at: '2026-10-15T00:01:00Z', revision: 2, checkpoint_status: 'not_started', checkpoint: null, receipt: { operation_id: 'op_imported', generation: 1, saved: true, committed, synced: false, commit_oid: committed ? 'e'.repeat(40) : null } });
}
export const response = (value: unknown, status = 200) => new Response(JSON.stringify(value), { status, headers: { 'Content-Type': 'application/json' } });
export function originalResponse(headers: Record<string, string> = {}, body: Uint8Array = rawBytes) { return new Response(body as unknown as BodyInit, { headers: { 'Content-Type': 'application/octet-stream', 'Content-Disposition': 'attachment; filename="parkd-sheet-import-source.csv"', 'Content-Length': String(rawBytes.length), 'X-Content-Type-Options': 'nosniff', 'X-GDP-Project-ID': scope.projectId, 'X-GDP-Source-ID': sourceId, 'X-GDP-Source-SHA256': sha256, ...headers } }); }
export function fileFromBytes(bytes: Uint8Array = rawBytes, name = '원본.csv') { const file = new File([bytes as unknown as BlobPart], name); Object.defineProperty(file, 'arrayBuffer', { configurable: true, value: async () => new Uint8Array(bytes).buffer }); return file; }
