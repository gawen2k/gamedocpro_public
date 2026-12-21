import type { CellPatch, Column, SheetSchema, SheetFilterGroup, SheetPredicate } from '../../../packages/contracts/http-types';
export type { Column, SheetSchema, SheetQueryResult, SheetSchemaView, SheetRowView, SheetQueryRow as SheetRow } from '../../../packages/contracts/http-types';
import type { SheetQueryRow as SheetRow } from '../../../packages/contracts/http-types';
import { t } from './i18n';
export type Scalar = string | number | boolean | null;
export interface SheetRoute { projectId: string; sheetId: string | null; rowId: string | null; columnId: string | null }
export interface CellSelection { rowId: string; columnId: string }
export interface CellDraft { rowId: string; columnId: string; input: string | null; value: Scalar; expectedRowDigest: string; error: string | null }
export type CellDrafts = Record<string, CellDraft>;
export interface PastePlanCell { columnId: string; columnLabel: string; input: string; value: Scalar; error: string | null }
export interface PastePlanRequiredColumn { readonly columnId: string; readonly label: string; readonly hasDefault: boolean }
export interface PastePlanRow { inputRow: number; rowId: string | null; expectedRowDigest: string | null; cells: PastePlanCell[]; missingRequiredColumns: readonly PastePlanRequiredColumn[] }
export interface PastePlanError { inputRow: number; columnId: string | null; message: string }
export interface PasteOverflowPlan { inputRows: number; inputCells: number; existingRowCount: number; proposedRowCount: number; columns: { id: string; label: string }[]; rows: PastePlanRow[]; errors: PastePlanError[] }
export interface FilterCondition { id: string; columnId: string; op: 'eq' | 'ne' | 'lt' | 'lte' | 'gt' | 'gte' | 'contains' | 'is_null'; text: string }
export type FilterNode = SheetPredicate | SheetFilterGroup;
const fixedId = /^[a-z]+_[A-Za-z0-9][A-Za-z0-9_-]*$/;

export function sheetRoute(path: string, search: string): SheetRoute | null {
  const match = /^\/p\/([^/]+)\/sheets(?:\/([^/]+))?$/.exec(path);
  if (!match) return null;
  try {
    const projectId = decodeURIComponent(match[1]); const sheetId = match[2] ? decodeURIComponent(match[2]) : null;
    const params = new URLSearchParams(search); const rowId = params.get('row'); const columnId = params.get('col');
    if (!fixedId.test(projectId) || (sheetId && !/^sheet_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(sheetId)) || (rowId && !/^row_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(rowId)) || (columnId && (!rowId || !/^col_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(columnId)))) return null;
    return { projectId, sheetId, rowId, columnId };
  } catch { return null; }
}
export function sheetUrl(projectId: string, sheetId?: string | null, rowId?: string | null, columnId?: string | null) {
  const params = new URLSearchParams(); if (rowId) params.set('row', rowId); if (rowId && columnId) params.set('col', columnId);
  return `/p/${encodeURIComponent(projectId)}/sheets${sheetId ? `/${encodeURIComponent(sheetId)}` : ''}${rowId ? `?${params}` : ''}`;
}
export function scalarText(value: Scalar | undefined): string { return value === null || value === undefined ? '' : String(value); }
export function displayScalar(value: Scalar | undefined): string { return value === null || value === undefined ? t('값 없음') : String(value); }
export function cellKey(rowId: string, columnId: string) { return `${rowId}/${columnId}`; }
export function draftValue(row: SheetRow, columnId: string, drafts: CellDrafts): Scalar | undefined {
  const draft = drafts[cellKey(row.row_id, columnId)];
  return draft ? draft.error ? draft.input : draft.value : row.values[columnId];
}
export function displayCell(row: SheetRow, columnId: string, drafts: CellDrafts): string {
  const error = drafts[cellKey(row.row_id, columnId)]?.error ?? row.errors[columnId]?.message;
  return error ? t('오류: {error}', { error }) : displayScalar(draftValue(row, columnId, drafts));
}
export function decimalInput(text: string, scale: number): string {
  if (!Number.isInteger(scale) || scale < 0 || scale > 28 || !/^-?\d+(?:\.\d+)?$/.test(text)) throw new Error(t('소수 값을 숫자로 입력해 주세요.'));
  const negative = text.startsWith('-'); const [integer, fraction = ''] = text.replace(/^-/, '').split('.');
  if (fraction.length > scale) throw new Error(t('소수점 아래 {scale}자리까지 입력해 주세요.', { scale }));
  const whole = integer.replace(/^0+(?=\d)/, ''); const tail = fraction.padEnd(scale, '0');
  const zero = /^0+$/.test(whole + tail);
  return `${negative && !zero ? '-' : ''}${whole}${scale ? `.${tail}` : ''}`;
}
export function parseCell(column: Column, input: string | null): Scalar {
  if (column.kind === 'formula' || !column.editable) throw new Error(t('이 열은 읽기 전용입니다.'));
  if (input === null) { if (!column.nullable) throw new Error(t('값이 필요한 열입니다.')); return null; }
  if (column.kind === 'text') return input;
  if (column.kind === 'integer') {
    if (!/^-?\d+$/.test(input)) throw new Error(t('정수를 입력해 주세요.'));
    const value = Number(input); if (!Number.isSafeInteger(value)) throw new Error(t('안전한 정수 범위를 넘었습니다.'));
    if (column.constraints?.minimum != null && value < column.constraints.minimum) throw new Error(t('최소값은 {value}입니다.', { value: column.constraints.minimum }));
    if (column.constraints?.maximum != null && value > column.constraints.maximum) throw new Error(t('최대값은 {value}입니다.', { value: column.constraints.maximum }));
    return value;
  }
  if (column.kind === 'decimal') return decimalInput(input, column.constraints?.scale ?? 0);
  if (column.kind === 'boolean') { if (input === 'true') return true; if (input === 'false') return false; throw new Error(t('true 또는 false를 선택해 주세요.')); }
  if (column.kind === 'enum') { if (!column.constraints?.enum_values?.includes(input)) throw new Error(t('허용된 값 중에서 선택해 주세요.')); return input; }
  const prefix = column.kind === 'asset_ref' ? 'asset' : column.constraints?.ref_kind;
  if (!prefix || !new RegExp(`^${prefix}_[A-Za-z0-9][A-Za-z0-9_-]*$`).test(input)) throw new Error(t('참조할 자료를 선택해 주세요.'));
  return input;
}
export function makeDraft(column: Column, row: SheetRow, input: string | null): CellDraft {
  let value: Scalar = null; let error: string | null = null;
  try { value = parseCell(column, input); } catch (problem) { error = problem instanceof Error ? problem.message : t('값을 확인해 주세요.'); }
  return { rowId: row.row_id, columnId: column.id, input, value, expectedRowDigest: row.digest, error };
}
export function mergeDrafts(previous: CellDrafts, incoming: CellDraft[], rows: SheetRow[]): CellDrafts {
  const next = { ...previous }; const original = new Map(rows.map(row => [row.row_id, row]));
  for (const draft of incoming) {
    const key = cellKey(draft.rowId, draft.columnId); const old = previous[key];
    const value = { ...draft, expectedRowDigest: old?.expectedRowDigest ?? draft.expectedRowDigest };
    if (!value.error && Object.is(original.get(value.rowId)?.values[value.columnId], value.value)) delete next[key]; else next[key] = value;
  }
  return next;
}
export function parseTsv(text: string): string[][] {
  return text.replace(/\r\n/g, '\n').replace(/\r/g, '\n').replace(/\n$/, '').split('\n').map(line => line.split('\t'));
}
export function pasteDrafts(rows: SheetRow[], columns: Column[], start: readonly [number, number], values: readonly (readonly string[])[]): CellDraft[] {
  const [column, row] = start;
  if (!Number.isInteger(column) || !Number.isInteger(row) || column < 0 || row < 0 || !values.length) throw new Error(t('붙여넣기 시작 셀을 선택해 주세요.'));
  if (row + values.length > rows.length) throw new Error(t('붙여넣기 {count}행이 현재 표시 범위를 넘습니다. 입력은 보존했습니다. 필요한 행을 추가하거나 보기 범위를 바꾼 뒤 다시 적용해 주세요.', { count: values.length }));
  if (rows.slice(row, row + values.length).some(row => row.status === 'archived')) throw new Error(t('읽기 전용인 보관 행이 범위에 포함돼 있습니다. 붙여넣기 전체를 적용하지 않았습니다.'));
  if (values.some(value => !value.length || column + value.length > columns.length)) throw new Error(t('붙여넣기 열 범위를 넘습니다. 입력은 모두 보존했습니다.'));
  const result: CellDraft[] = [];
  for (let y = 0; y < values.length; y++) for (let x = 0; x < values[y].length; x++) {
    const draft = makeDraft(columns[column + x], rows[row + y], values[y][x]);
    if (draft.error) throw new Error(t('{row}행 · {column}: {error} 범위 전체를 적용하지 않았습니다.', { row: y + 1, column: columns[column + x].label, error: draft.error }));
    result.push(draft);
  }
  if (result.length > 10000) throw new Error(t('한 번에 10,000셀까지 적용할 수 있습니다.'));
  return result;
}
export function planPasteOverflow(schema: SheetSchema, rows: readonly SheetRow[], columns: readonly Column[], start: readonly [number, number], values: readonly (readonly string[])[]): PasteOverflowPlan | null {
  const [column, row] = start;
  if (!Number.isInteger(column) || !Number.isInteger(row) || column < 0 || column >= columns.length || row < 0 || row > rows.length || !values.length) throw new Error(t('붙여넣기 시작 셀을 선택해 주세요.'));
  if (row + values.length <= rows.length) return null;
  if (values.some(value => !value.length || column + value.length > columns.length)) throw new Error(t('붙여넣기 열 범위를 넘습니다. 입력은 모두 보존했습니다.'));
  const inputCells = values.reduce((count, value) => count + value.length, 0);
  if (inputCells > 10000) throw new Error(t('한 번에 10,000셀까지 계획할 수 있습니다. 입력은 모두 보존했습니다.'));
  const width = Math.max(...values.map(value => value.length));
  const targetColumns = columns.slice(column, column + width);
  const schemaIds = new Set(schema.columns.map(item => item.id));
  if (new Set(targetColumns.map(item => item.id)).size !== targetColumns.length || targetColumns.some(item => !schemaIds.has(item.id))) throw new Error(t('현재 표시 열과 시트 원본의 고정 ID를 확인해 주세요. 입력은 모두 보존했습니다.'));
  const existingRowCount = Math.min(values.length, rows.length - row);
  const errors: PastePlanError[] = [];
  // Share only plan-owned immutable metadata, never the mutable source columns.
  const missingByWidth = new Map<number, readonly PastePlanRequiredColumn[]>();
  const plannedRows = values.map<PastePlanRow>((inputs, index) => {
    const inputRow = index + 1; const original = rows[row + index];
    if (original?.status === 'archived') errors.push({ inputRow, columnId: null, message: t('읽기 전용인 보관 행이 범위에 포함돼 있습니다.') });
    const cells = inputs.map<PastePlanCell>((input, offset) => {
      const target = targetColumns[offset]; let value: Scalar = null; let error: string | null = null;
      try { value = parseCell(target, input); } catch (problem) { error = problem instanceof Error ? problem.message : t('값을 확인해 주세요.'); }
      if (error) errors.push({ inputRow, columnId: target.id, message: error });
      return { columnId: target.id, columnLabel: target.label, input, value, error };
    });
    let missingRequiredColumns: readonly PastePlanRequiredColumn[] = [];
    if (!original) {
      const known = missingByWidth.get(inputs.length);
      if (known) missingRequiredColumns = known;
      else {
        const provided = new Set(cells.map(cell => cell.columnId));
        missingRequiredColumns = Object.freeze(schema.columns.filter(item => item.kind !== 'formula' && !item.nullable && !provided.has(item.id)).map(item => Object.freeze({ columnId: item.id, label: item.label, hasDefault: item.default != null })));
        missingByWidth.set(inputs.length, missingRequiredColumns);
      }
    }
    return { inputRow, rowId: original?.row_id ?? null, expectedRowDigest: original?.digest ?? null, cells, missingRequiredColumns };
  });
  return { inputRows: values.length, inputCells, existingRowCount, proposedRowCount: values.length - existingRowCount,
    columns: targetColumns.map(item => ({ id: item.id, label: item.label })), rows: plannedRows, errors };
}
export function draftPatches(drafts: CellDrafts): CellPatch[] {
  const entries = Object.values(drafts); if (entries.some(entry => entry.error)) throw new Error(t('오류가 있는 셀을 먼저 고쳐 주세요.'));
  return entries.map(entry => ({ row_id: entry.rowId, column_id: entry.columnId, expected_row_digest: entry.expectedRowDigest, value: entry.value }));
}
export function rowValues(schema: SheetSchema, inputs: Record<string, string | null>): Record<string, Scalar> {
  return Object.fromEntries(schema.columns.filter(column => column.kind !== 'formula').map(column => [column.id, parseCell({ ...column, editable: true }, Object.hasOwn(inputs, column.id) ? inputs[column.id] : column.nullable ? null : '')]));
}
export function defaultInputs(schema: SheetSchema): Record<string, string | null> {
  return Object.fromEntries(schema.columns.filter(column => column.kind !== 'formula').map(column => [column.id,
    column.default != null ? scalarText(column.default) : column.nullable ? null : column.kind === 'boolean' ? 'false' : column.kind === 'integer' || column.kind === 'decimal' ? scalarText(column.constraints?.minimum ?? 0) : column.kind === 'enum' ? column.constraints?.enum_values?.[0] ?? '' : '',
  ]));
}
export function filterTree(schema: SheetSchema, conditions: FilterCondition[], mode: 'all' | 'any'): FilterNode | null {
  const children = conditions.map<SheetPredicate>(condition => {
    const column = schema.columns.find(column => column.id === condition.columnId); if (!column) throw new Error(t('필터 열을 선택해 주세요.'));
    return condition.op === 'is_null' ? { op: 'is_null', column_id: column.id } : { op: condition.op, column_id: column.id, value: column.kind === 'formula' ? condition.text : parseCell({ ...column, editable: true }, condition.text) };
  });
  return children.length ? { op: mode, children } : null;
}
