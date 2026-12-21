import type { Column, SheetSchema, SheetSchemaView } from './sheet';
import type { SheetSchemaReviewView } from './schemaReview';
export const scope = { projectId: `proj_${'1'.repeat(32)}` };
export const digest = 'a'.repeat(64); export const previewDigest = 'b'.repeat(64); export const reviewId = `sreview_${'2'.repeat(32)}`;
export function column(patch: Partial<Column> = {}): Column {
  return { id: 'col_hp', label: '체력', kind: 'integer', description: '기존 설명', nullable: false, editable: true, unit: 'HP', default: 0,
    constraints: { minimum: 0, maximum: null, scale: null, rounding: null, enum_values: null, unique: false, ref_kind: null }, formula: null, ...patch };
}
export function schema(): SheetSchema {
  return { format_version: 1, id: 'sheet_one', title: '몬스터', module: 'combat', status: 'draft', description: '시트 설명 보존', tags: ['원래'], aliases: [], related_ids: [], columns: [column(), column({ id: 'col_name', label: '이름', kind: 'text', unit: null, default: '', constraints: { minimum: null, maximum: null, scale: null, rounding: null, enum_values: null, unique: false, ref_kind: null } })] };
}
export function schemaView(): SheetSchemaView { return { schema: schema(), digest, generation: 1 } as SheetSchemaView; }
export function review(patch: Partial<SheetSchemaReviewView> = {}): SheetSchemaReviewView {
  const before = schema(); const after = { ...schema(), columns: schema().columns.map((item, index) => index === 0 ? { ...item, label: '최대 체력' } : item) };
  return { id: reviewId, project_id: scope.projectId, storage: 'local' as const, sheet_id: 'sheet_one', request_id: 'req_one', expected_schema_digest: digest, preview_digest: previewDigest, revision: 1,
    status: 'ready', freshness: 'current', created_at: '2026-10-16T01:00:00Z', finished_at: null, error: null, checkpoint: null, receipt: null,
    preview: { digest: previewDigest, before_schema: before, after_schema: after, total_rows: 2, affected_row_ids: [], added_column_ids: [], removed_column_ids: [], discarded_values: 0, changed_files: ['sheets/sheet_one/schema.json'], diff: '-체력\n+최대 체력\n<script>attack()</script>', warnings: [], head_oid: '4'.repeat(40), read_digest: 'c'.repeat(64) }, ...patch } as SheetSchemaReviewView;
}
export function applied(value = review()): SheetSchemaReviewView {
  return { ...value, status: 'applied', freshness: 'historical', revision: 2, finished_at: '2026-10-16T01:01:00Z', checkpoint: null, receipt: { operation_id: 'op_one', generation: 2, saved: true, committed: false, synced: false, commit_oid: null } };
}
export function conflicted(value = review()): SheetSchemaReviewView {
  return { ...value, status: 'conflicted', freshness: 'conflicted', finished_at: '2026-10-16T01:01:00Z', preview: null, error: { code: 'sheet_schema_review_stale', message: '실제 원문 변경' } };
}
export function page(values: SheetSchemaReviewView[] = []) {
  return { project_id: scope.projectId, storage: 'local' as const, sheet_id: 'sheet_one', limit: 20, offset: 0, total: values.length, digest, items: values.map(({ preview: _preview, checkpoint: _checkpoint, receipt: _receipt, ...summary }) => summary) };
}
export const response = (value: unknown, status = 200) => new Response(JSON.stringify(value), { status, headers: { 'Content-Type': 'application/json' } });
