import { ApiError } from './apiError';
import type { ProjectScope } from './projectScope';
import { projectRequest } from './project';
import { validSearchScope } from './search';
import { mutationTicket, type MutationTicket } from './workspace';
import { t } from './i18n';
import type { Column, SheetSchema, SheetQueryResult, SheetSchemaView, SheetSchemaReviewDecisionInput, SheetSchemaReviewList, SheetSchemaReviewPrepareInput, SheetSchemaReviewView } from '../../../packages/contracts/http-types';

export type { SheetSchemaReviewView, SheetSchemaReviewList };
type Bound = { origin: string; scope: ProjectScope; sheetId: string };
export type SchemaReviewTicket = { binding: Bound } & (
  { action: 'prepare'; ticket: MutationTicket<SheetSchemaReviewPrepareInput> }
  | { action: 'apply' | 'discard'; id: string; expectedSchemaDigest: string; ticket: MutationTicket<SheetSchemaReviewDecisionInput> }
);
export type SchemaReviewHint = { version: 1; binding: Bound; lastId: string | null; pending: SchemaReviewTicket | null };
const bindings = new WeakMap<SheetSchemaReviewView, Bound>(); const memory = new Map<string, SchemaReviewHint>();
const digest = /^[a-f0-9]{64}$/; const id = /^sreview_[a-f0-9]{32}$/;
const columnId = /^col_[A-Za-z0-9][A-Za-z0-9_-]*$/; const rowId = /^row_[A-Za-z0-9][A-Za-z0-9_-]*$/;
const object = (value: unknown): value is Record<string, unknown> => !!value && typeof value === 'object' && !Array.isArray(value);
const counter = (value: unknown, max = Number.MAX_SAFE_INTEGER): value is number => Number.isSafeInteger(value) && (value as number) >= 0 && (value as number) <= max;
const text = (value: unknown, max: number): value is string => typeof value === 'string' && value.length <= max;
const exact = (value: Record<string, unknown>, keys: string[]) => Object.keys(value).length === keys.length && keys.every(key => key in value);
const same = (left: unknown, right: unknown) => canonical(left) === canonical(right);
function canonical(value: unknown): string { return JSON.stringify(value, (_key, item: unknown) => object(item) ? Object.fromEntries(Object.keys(item).sort().map(key => [key, item[key]])) : item); }
const origin = () => window.location.origin;
function currentBinding(scope: ProjectScope, sheet: string): Bound {
  return { origin: origin(), scope: { projectId: scope.projectId }, sheetId: sheet };
}
function problem() { return new ApiError(t('요청한 시트와 열 검토 응답을 확인하지 못했습니다. 원래 요청은 보존했습니다.'), 200); }
function base(scope: ProjectScope, sheet: string) {
  if (!validSearchScope(scope) || !/^sheet_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(sheet)) throw new ApiError(t('열을 편집할 시트를 확인해 주세요.'), 422);
  return `/projects/${encodeURIComponent(scope.projectId)}`;
}
function path(scope: ProjectScope, sheet: string, reviewId?: string) {
  const prefix = base(scope, sheet);
  if (reviewId && !id.test(reviewId)) throw new ApiError(t('열 검토 식별자를 확인해 주세요.'), 422);
  return reviewId ? `${prefix}/sheet-schema-reviews/${reviewId}` : `${prefix}/sheets/${encodeURIComponent(sheet)}/schema-reviews`;
}
/** The review stays with the origin, project and sheet it was started on. */
function bind(scope: ProjectScope, sheet: string, expected?: Bound): Bound {
  base(scope, sheet); const binding = currentBinding(scope, sheet);
  if (expected && !same(expected, binding)) throw new ApiError(t('원래 열 검토의 대상 환경이 다릅니다. 원래 요청은 보존했습니다.'), 403);
  return binding;
}
function normalized(column: Column) {
  return { ...column, default: column.default ?? null, unit: column.unit ?? null, formula: column.formula ?? null,
    constraints: { minimum: null, maximum: null, scale: null, rounding: null, enum_values: null, unique: false, ref_kind: null, ...column.constraints } };
}
function validFormula(value: unknown, depth = 0, budget = { nodes: 0 }): boolean {
  if (!object(value) || depth > 32 || ++budget.nodes > 512) return false;
  if (value.op === 'literal') return exact(value, ['op', 'value']) && (value.value === null || typeof value.value === 'string' || typeof value.value === 'boolean' || Number.isSafeInteger(value.value));
  if (value.op === 'column') return exact(value, ['op', 'column_id']) && typeof value.column_id === 'string' && columnId.test(value.column_id);
  return exact(value, ['op', 'args']) && ['add', 'subtract', 'multiply', 'divide', 'eq', 'lt', 'lte', 'gt', 'gte', 'min', 'max', 'round', 'coalesce', 'lookup'].includes(value.op as string) && Array.isArray(value.args) && value.args.length > 0 && value.args.length <= 32 && value.args.every(child => validFormula(child, depth + 1, budget));
}
function validColumns(value: unknown): value is Column[] {
  return Array.isArray(value) && value.length > 0 && value.length <= 256 && new Set(value.map(column => object(column) ? column.id : null)).size === value.length && value.every(column => object(column) && Object.keys(column).every(key => ['id', 'label', 'kind', 'description', 'nullable', 'editable', 'unit', 'default', 'constraints', 'formula'].includes(key)) && typeof column.id === 'string' && columnId.test(column.id) && typeof column.label === 'string' && typeof column.description === 'string' && typeof column.nullable === 'boolean' && typeof column.editable === 'boolean' && ['text', 'integer', 'decimal', 'boolean', 'enum', 'ref', 'asset_ref', 'formula'].includes(column.kind as string) && (column.unit === undefined || column.unit === null || typeof column.unit === 'string') && (column.default === undefined || column.default === null || typeof column.default === 'string' || typeof column.default === 'boolean' || Number.isSafeInteger(column.default)) && (column.constraints === undefined || object(column.constraints) && Object.keys(column.constraints).every(key => ['minimum', 'maximum', 'scale', 'rounding', 'enum_values', 'unique', 'ref_kind'].includes(key))) && (column.kind === 'formula' ? column.editable === false && validFormula(column.formula) : column.formula === undefined || column.formula === null));
}
function validTicket(value: unknown): value is SchemaReviewTicket {
  if (!object(value) || !object(value.binding) || !exact(value.binding, ['origin', 'scope', 'sheetId']) || typeof value.binding.origin !== 'string' || !object(value.binding.scope) || !validSearchScope(value.binding.scope as unknown as ProjectScope) || !exact(value.binding.scope, ['projectId']) || typeof value.binding.sheetId !== 'string' || !/^sheet_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(value.binding.sheetId) || !object(value.ticket) || !exact(value.ticket, ['key', 'body']) || typeof value.ticket.key !== 'string' || !/^[A-Za-z0-9_-]{16,100}$/.test(value.ticket.key) || !object(value.ticket.body) || typeof value.ticket.body.request_id !== 'string' || !/^req_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(value.ticket.body.request_id)) return false;
  const body = value.ticket.body;
  if (value.action === 'prepare') return exact(value, ['action', 'binding', 'ticket']) && exact(body, ['request_id', 'sheet_id', 'expected_schema_digest', 'columns', 'column_mapping', 'description', 'allow_value_loss']) && body.sheet_id === value.binding.sheetId && typeof body.expected_schema_digest === 'string' && digest.test(body.expected_schema_digest) && validColumns(body.columns) && object(body.column_mapping) && Object.keys(body.column_mapping).length <= 256 && Object.entries(body.column_mapping).every(([old, next]) => columnId.test(old) && (next === null || typeof next === 'string' && columnId.test(next) && (body.columns as Column[]).some(column => column.id === next))) && typeof body.description === 'string' && body.description.trim().length > 0 && body.description.length <= 2000 && typeof body.allow_value_loss === 'boolean';
  return ['apply', 'discard'].includes(value.action as string) && exact(value, ['action', 'binding', 'id', 'expectedSchemaDigest', 'ticket']) && typeof value.id === 'string' && id.test(value.id) && typeof value.expectedSchemaDigest === 'string' && digest.test(value.expectedSchemaDigest) && exact(body, ['request_id', 'expected_preview_digest']) && typeof body.expected_preview_digest === 'string' && digest.test(body.expected_preview_digest);
}
export function validateSchemaReview(scope: ProjectScope, sheet: string, value: SheetSchemaReviewView, expectedId?: string) {
  if (!value || value.project_id !== scope.projectId || value.storage !== 'local' || value.sheet_id !== sheet || !id.test(value.id) || expectedId && value.id !== expectedId || !/^req_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(value.request_id) || !digest.test(value.expected_schema_digest) || !digest.test(value.preview_digest) || !counter(value.revision) || value.revision < 1 || !['ready', 'no_change', 'applied', 'discarded', 'conflicted'].includes(value.status) || value.freshness !== (value.status === 'conflicted' ? 'conflicted' : ['applied', 'discarded'].includes(value.status) ? 'historical' : 'current') || !text(value.created_at, 64) || !Number.isFinite(Date.parse(value.created_at)) || (value.status === 'ready' ? value.finished_at !== null : !text(value.finished_at, 64) || !Number.isFinite(Date.parse(value.finished_at)))) throw problem();
  const preview = value.preview;
  if (value.status === 'conflicted') { if (preview !== null || value.receipt !== null || !value.error) throw problem(); }
  else {
    if (!preview || preview.digest !== value.preview_digest || value.error !== null || preview.before_schema?.id !== sheet || preview.after_schema?.id !== sheet || !validColumns(preview.before_schema.columns) || !validColumns(preview.after_schema.columns) || !counter(preview.total_rows) || !Array.isArray(preview.affected_row_ids) || preview.affected_row_ids.length > Math.min(10000, preview.total_rows) || preview.affected_row_ids.some(row => !rowId.test(row)) || new Set(preview.affected_row_ids).size !== preview.affected_row_ids.length || !counter(preview.discarded_values) || !Array.isArray(preview.changed_files) || preview.changed_files.length > 257 || new Set(preview.changed_files).size !== preview.changed_files.length || preview.changed_files.some(file => !text(file, 4096) || file.startsWith('/') || file.split('/').some(part => !part || part === '..' || part === '.')) || !text(preview.diff, 262144) || Boolean(preview.diff) !== Boolean(preview.changed_files.length) || !Array.isArray(preview.warnings) || preview.warnings.length > 32 || !preview.warnings.every(warning => text(warning, 262144)) || !/^(?:[a-f0-9]{40}|[a-f0-9]{64})$/.test(preview.head_oid) || !digest.test(preview.read_digest)) throw problem();
    const before = new Set(preview.before_schema.columns.map(column => column.id)); const after = new Set(preview.after_schema.columns.map(column => column.id));
    if (!same(preview.added_column_ids, [...after].filter(column => !before.has(column)).sort()) || !same(preview.removed_column_ids, [...before].filter(column => !after.has(column)).sort()) || value.status === 'no_change' && preview.changed_files.length || ['ready', 'applied'].includes(value.status) && !preview.changed_files.length) throw problem();
    const { columns: _old, ...oldMetadata } = preview.before_schema; const { columns: _new, ...newMetadata } = preview.after_schema;
    if (!same(oldMetadata, newMetadata)) throw problem();
  }
  if (value.status === 'applied') {
    const receipt = value.receipt;
    if (!receipt || receipt.saved !== true || !/^op_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(receipt.operation_id) || !counter(receipt.generation) || typeof receipt.committed !== 'boolean' || receipt.synced !== false || (receipt.committed ? !/^(?:[a-f0-9]{40}|[a-f0-9]{64})$/.test(receipt.commit_oid ?? '') : receipt.commit_oid !== null)) throw problem();
  } else if (value.receipt !== null) throw problem();
  const bound = currentBinding(scope, sheet); if (bound) bindings.set(value, structuredClone(bound)); return value;
}
export function schemaReviewPrepareTicket(scope: ProjectScope, schema: SheetSchema, expected: string, columns: Column[], mapping: Record<string, string | null>, description: string, allowLoss: boolean): SchemaReviewTicket {
  const binding = currentBinding(scope, schema.id);
  if (!binding || !digest.test(expected) || !columns.length || columns.length > 256 || columns.some(column => !columnId.test(column.id)) || new Set(columns.map(column => column.id)).size !== columns.length || !description.trim() || description.length > 2000 || Object.entries(mapping).some(([old, next]) => !schema.columns.some(column => column.id === old) || next !== null && !columns.some(column => column.id === next))) throw new ApiError(t('현재 시트와 열 매핑·변경 설명을 확인해 주세요.'), 422);
  return { action: 'prepare', binding: structuredClone(binding), ticket: mutationTicket({ sheet_id: schema.id, expected_schema_digest: expected, columns: structuredClone(columns), column_mapping: { ...mapping }, description, allow_value_loss: allowLoss }) };
}
export function schemaReviewDecisionTicket(value: SheetSchemaReviewView, action: 'apply' | 'discard'): SchemaReviewTicket {
  const binding = bindings.get(value);
  if (!binding || (action === 'apply' ? value.status !== 'ready' || value.freshness !== 'current' || !value.preview : !['ready', 'no_change', 'conflicted'].includes(value.status))) throw new ApiError(t('결정할 열 검토와 현재 읽기 권한을 확인해 주세요.'), 422);
  return { action, binding: structuredClone(binding), id: value.id, expectedSchemaDigest: value.expected_schema_digest, ticket: mutationTicket({ expected_preview_digest: value.preview_digest }) };
}
function matches(ticket: SchemaReviewTicket, value: SheetSchemaReviewView) {
  if (ticket.action !== 'prepare') return value.id === ticket.id && value.expected_schema_digest === ticket.expectedSchemaDigest && value.preview_digest === ticket.ticket.body.expected_preview_digest;
  const input = ticket.ticket.body;
  return value.request_id === input.request_id && value.expected_schema_digest === input.expected_schema_digest && (!value.preview || same(value.preview.after_schema.columns.map(normalized), input.columns.map(normalized)));
}
export function schemaReviewTicketOutcome(ticket: SchemaReviewTicket, value: SheetSchemaReviewView) {
  // Callers use this only after the exact original POST. A conflicted projection
  // still acknowledges that prepare; GET observations never resolve a ticket.
  return matches(ticket, value) && (ticket.action === 'prepare' || value.status === (ticket.action === 'apply' ? 'applied' : 'discarded'));
}
export async function runSchemaReviewTicket(scope: ProjectScope, sheet: string, ticket: SchemaReviewTicket, signal: AbortSignal = new AbortController().signal) {
  if (!validTicket(ticket)) throw new ApiError(t('원래 열 검토 요청의 형식을 확인해 주세요. 요청은 보존했습니다.'), 422);
  const auth = bind(scope, sheet, ticket.binding);
  const endpoint = ticket.action === 'prepare' ? path(scope, sheet) : `${path(scope, sheet, ticket.id)}/${ticket.action}`;
  const raw = await projectRequest<SheetSchemaReviewView>(`${endpoint}`, { method: 'POST', key: ticket.ticket.key, body: ticket.ticket.body, signal });
  bind(scope, sheet, auth); const value = validateSchemaReview(scope, sheet, raw, ticket.action === 'prepare' ? undefined : ticket.id);
  if (!matches(ticket, value)) throw problem(); return value;
}
export async function readSchemaReview(scope: ProjectScope, sheet: string, reviewId: string, signal: AbortSignal = new AbortController().signal) {
  const auth = bind(scope, sheet); const raw = await projectRequest<SheetSchemaReviewView>(`${path(scope, sheet, reviewId)}`, { signal });
  bind(scope, sheet, auth); return validateSchemaReview(scope, sheet, raw, reviewId);
}
export async function listSchemaReviews(scope: ProjectScope, sheet: string, signal: AbortSignal = new AbortController().signal) {
  const auth = bind(scope, sheet);
  const value = await projectRequest<SheetSchemaReviewList>(`${path(scope, sheet)}?limit=20&offset=0`, { signal });
  bind(scope, sheet, auth);
  if (!value || value.project_id !== scope.projectId || value.storage !== 'local' || value.sheet_id !== sheet || value.limit !== 20 || value.offset !== 0 || !counter(value.total) || !digest.test(value.digest) || !Array.isArray(value.items) || value.items.length > Math.min(20, value.total) || new Set(value.items.map(item => item.id)).size !== value.items.length || value.items.some(item => !id.test(item.id) || item.project_id !== scope.projectId || item.storage !== 'local' || item.sheet_id !== sheet)) throw problem();
  return value;
}
function hintKey(bound: Bound) { return `gdp.schema-review.v1.${encodeURIComponent(bound.origin)}.${bound.scope.projectId}.${bound.sheetId}`; }
export function schemaReviewBindingKey(scope: ProjectScope, sheet: string) { return hintKey(currentBinding(scope, sheet)); }
export function readSchemaReviewHint(scope: ProjectScope, sheet: string): SchemaReviewHint | null {
  const bound = currentBinding(scope, sheet); const key = hintKey(bound); let raw: string | null;
  try { raw = sessionStorage.getItem(key); } catch { return memory.get(key) ?? null; }
  if (raw === null) return null;
  try {
    if (raw.length > 1024 * 1024) throw new Error('size'); const value: unknown = JSON.parse(raw);
    if (!object(value) || !exact(value, ['version', 'binding', 'lastId', 'pending']) || value.version !== 1 || !same(value.binding, bound) || value.lastId !== null && (typeof value.lastId !== 'string' || !id.test(value.lastId)) || value.pending !== null && (!validTicket(value.pending) || !same(value.pending.binding, bound))) throw new Error('identity');
    return structuredClone(value) as unknown as SchemaReviewHint;
  } catch { throw new ApiError(t('브라우저의 원래 열 변경 요청을 확인하지 못했습니다. 기록을 지우지 않고 저장된 검토를 다시 확인해 주세요.'), 422); }
}
export function saveSchemaReviewHint(scope: ProjectScope, sheet: string, lastId: string | null, pending: SchemaReviewTicket | null) {
  const bound = pending?.binding ?? currentBinding(scope, sheet);
  const key = hintKey(bound); const value = structuredClone({ version: 1 as const, binding: bound, lastId, pending }); memory.set(key, value);
  try { sessionStorage.setItem(key, JSON.stringify(value)); return true; } catch { return false; }
}
export async function readFormulaReferences(scope: ProjectScope, sheet: string, target: string, signal: AbortSignal, cursor?: string) {
  const auth = bind(scope, sheet); const prefix = base(scope, target);
  const schema = await projectRequest<SheetSchemaView>(`${prefix}/sheets/${encodeURIComponent(target)}/schema`, { signal });
  if (schema?.schema?.id !== target || !digest.test(schema.digest)) throw problem();
  const query = await projectRequest<SheetQueryResult>(`${prefix}/sheets/${encodeURIComponent(target)}/query`, { method: 'POST', body: { expected_schema_digest: schema.digest, limit: 100, ...(cursor ? { cursor } : {}) }, key: crypto.randomUUID(), signal });
  bind(scope, sheet, auth);
  if (!query || query.sheet_id !== target || query.schema_digest !== schema.digest || !Array.isArray(query.rows) || query.rows.length > 100 || query.rows.some(row => !rowId.test(row.row_id))) throw problem();
  return { schema, query };
}
export async function issueSchemaReviewColumns(scope: ProjectScope, sheet: string, ticket: MutationTicket<{ kinds: 'col'[]; request_id: string }>, signal: AbortSignal) {
  const expected = currentBinding(scope, sheet);
  const auth = bind(scope, sheet, expected);
  const value = await projectRequest<{ ids: string[] }>(`${base(scope, sheet)}/ids`, { method: 'POST', key: ticket.key, body: ticket.body, signal });
  bind(scope, sheet, auth);
  if (!value || !Array.isArray(value.ids) || value.ids.length !== ticket.body.kinds.length || new Set(value.ids).size !== value.ids.length || value.ids.some(value => !columnId.test(value))) throw problem();
  return value.ids;
}
