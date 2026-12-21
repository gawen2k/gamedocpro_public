import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { getDefaultTheme, GridCellKind } from '@glideapps/glide-data-grid';
import { SheetCellOverlay, type SheetCellOverlayProps } from './SheetGrid';
import { cellKey, decimalInput, defaultInputs, displayCell, draftPatches, draftValue, filterTree, makeDraft, mergeDrafts, parseCell, parseTsv, pasteDrafts, planPasteOverflow, rowValues, sheetRoute, sheetUrl, type Column, type SheetRow, type SheetSchema } from './sheet';
import { newColumn, schemaColumns } from './SheetForms';

function column(id: string, kind: Column['kind'], options: Partial<Column> = {}): Column {
  return { id, label: id, description: '', kind, editable: kind !== 'formula', nullable: false, constraints: {}, ...options };
}
const code = column('col_code', 'text'); const name = column('col_name', 'text'); const hp = column('col_hp', 'integer', { constraints: { minimum: 0, maximum: 100000 } });
function row(id: string, value: number): SheetRow { return { row_id: id, status: 'draft', digest: id.padEnd(64, 'a'), values: { col_code: '001', col_name: '한글 원문', col_hp: value }, errors: {} }; }
const rows = [row('row_a', 100), row('row_b', 300)];
const schema: SheetSchema = { id: 'sheet_one', format_version: 1, title: '기획', module: 'combat', status: 'draft', description: '', tags: [], aliases: [], related_ids: [], columns: [code, name, hp] };

describe('sheet identities and typed editing', () => {
  it('round-trips sheet, row and column IDs and rejects escaping or mismatched route identities', () => {
    const parsed = new URL(sheetUrl('project_one', 'sheet_one', 'row_one', 'col_one'), 'http://127.0.0.1');
    expect(sheetRoute(parsed.pathname, parsed.search)).toEqual({ projectId: 'project_one', sheetId: 'sheet_one', rowId: 'row_one', columnId: 'col_one' });
    for (const path of ['/p/project_one/sheets/doc_one', '/p/%2fescape/sheets', '/p/project_one/sheets/%2e%2e', '/p/project_one/sheets/%']) expect(sheetRoute(path, '')).toBeNull();
    expect(sheetRoute('/p/project_one/sheets/sheet_one', '?col=col_one')).toBeNull();
    expect(sheetRoute('/p/project_one/sheets/sheet_one', '?row=blk_one')).toBeNull();
  });
  it('preserves text whitespace, Korean, leading zero and empty string independently of null', () => {
    expect(parseCell(code, '001')).toBe('001'); expect(parseCell(name, '한글  두 칸')).toBe('한글  두 칸'); expect(parseCell(code, '')).toBe('');
    expect(parseCell({ ...code, nullable: true }, null)).toBeNull(); expect(() => parseCell(code, null)).toThrow('값이 필요한');
  });
  it.each(['1.5', 'NaN', '', '9007199254740992', '-1', '100001'])('rejects invalid integer %s', value => expect(() => parseCell(hp, value)).toThrow());
  it('normalizes fixed scale decimals without converting them to binary floats', () => {
    expect(decimalInput('00012345678901234567890.1', 2)).toBe('12345678901234567890.10');
    expect(decimalInput('-0.00', 2)).toBe('0.00'); expect(decimalInput('0.100', 3)).toBe('0.100');
    expect(() => decimalInput('1.001', 2)).toThrow(); expect(() => decimalInput('1e2', 2)).toThrow();
  });
  it('validates booleans, enum values, ref IDs and read-only formula cells', () => {
    expect(parseCell(column('col_b', 'boolean'), 'false')).toBe(false);
    expect(() => parseCell(column('col_b', 'boolean'), '0')).toThrow();
    const choice = column('col_e', 'enum', { constraints: { enum_values: ['일반', '보스'] } }); expect(parseCell(choice, '보스')).toBe('보스'); expect(() => parseCell(choice, '그 외')).toThrow();
    expect(parseCell(column('col_ref', 'ref', { constraints: { ref_kind: 'doc' } }), 'doc_one')).toBe('doc_one');
    expect(() => parseCell(column('col_asset', 'asset_ref'), 'doc_one')).toThrow(); expect(() => parseCell(column('col_calc', 'formula'), '120')).toThrow();
    const typed = [code, hp, column('col_bool', 'boolean'), choice, column('col_ref', 'ref', { constraints: { ref_kind: 'doc' } }), column('col_asset', 'asset_ref'), column('col_decimal', 'decimal', { constraints: { scale: 2 } })];
    const inputs = ['001', '140', 'false', '보스', 'doc_one', 'asset_one', '00012345678901234567890.1'];
    const plan = planPasteOverflow({ ...schema, columns: typed }, [rows[0]], typed, [0, 0], [inputs, inputs])!;
    expect(plan.errors).toEqual([]); expect(plan.rows[1].cells.map(cell => cell.value)).toEqual(['001', 140, false, '보스', 'doc_one', 'asset_one', '12345678901234567890.10']);
    expect(plan.rows[1].cells.map(cell => cell.input)).toEqual(inputs); expect(plan.rows[1].missingRequiredColumns).toEqual([]);
  });
});
describe('atomic sheet range drafts', () => {
  it('freezes displayed row IDs and displayed columns after sort, filtering and reordering', () => {
    const changes = pasteDrafts([rows[1]], [hp, name], [0, 0], [['140', '한글 보스']]);
    expect(changes.map(change => [change.rowId, change.columnId, change.value, change.expectedRowDigest])).toEqual([['row_b', 'col_hp', 140, rows[1].digest], ['row_b', 'col_name', '한글 보스', rows[1].digest]]);
    expect(rows[0].values.col_hp).toBe(100); expect(rows[1].values.col_hp).toBe(300);
    expect(planPasteOverflow(schema, rows, [hp, name], [0, 0], [['140', '한글 보스']])).toBeNull();
    const selectedRows = [structuredClone(rows[1])]; const visible = [structuredClone(hp), structuredClone(name)];
    const inputs = [['140', '한글 보스'], ['150', '001'], ['160', ''], ['170']];
    const completeSchema = { ...schema, columns: [...structuredClone(schema.columns), column('col_default', 'integer', { default: 7, editable: false }), column('col_optional', 'text', { nullable: true }), column('col_formula', 'formula')] };
    const before = structuredClone({ selectedRows, visible, inputs, completeSchema });
    const plan = planPasteOverflow(completeSchema, selectedRows, visible, [0, 0], inputs)!;
    expect({ selectedRows, visible, inputs, completeSchema }).toEqual(before);
    expect(plan).toMatchObject({ inputRows: 4, inputCells: 7, existingRowCount: 1, proposedRowCount: 3, columns: [{ id: 'col_hp', label: 'col_hp' }, { id: 'col_name', label: 'col_name' }], errors: [] });
    expect(plan.rows.map(item => [item.inputRow, item.rowId, item.expectedRowDigest])).toEqual([[1, rows[1].row_id, rows[1].digest], [2, null, null], [3, null, null], [4, null, null]]);
    expect(plan.rows[1].missingRequiredColumns).toEqual([{ columnId: 'col_code', label: 'col_code', hasDefault: false }, { columnId: 'col_default', label: 'col_default', hasDefault: true }]);
    expect(plan.rows[2].missingRequiredColumns).toBe(plan.rows[1].missingRequiredColumns);
    expect(Object.isFrozen(plan.rows[1].missingRequiredColumns)).toBe(true); expect(Object.isFrozen(plan.rows[1].missingRequiredColumns[0])).toBe(true);
    expect(plan.rows[3].missingRequiredColumns.map(item => item.columnId)).toEqual(['col_code', 'col_name', 'col_default']);
    inputs[0][0] = 'changed'; selectedRows[0].row_id = 'row_changed'; selectedRows[0].digest = 'b'.repeat(64); visible[0].id = 'col_changed'; visible[1].label = 'changed label'; completeSchema.columns[0].label = 'changed required';
    expect(plan.rows[0]).toMatchObject({ rowId: 'row_b', expectedRowDigest: before.selectedRows[0].digest, cells: [{ columnId: 'col_hp', columnLabel: 'col_hp', input: '140', value: 140 }, { columnId: 'col_name', columnLabel: 'col_name', input: '한글 보스', value: '한글 보스' }] });
    expect(plan.columns).toEqual([{ id: 'col_hp', label: 'col_hp' }, { id: 'col_name', label: 'col_name' }]); expect(plan.rows[1].missingRequiredColumns[0].label).toBe('col_code');
  });
  it('validates 1,000 cells atomically and preserves all originals when the final cell fails', () => {
    const originals = Array.from({ length: 500 }, (_, index) => row(`row_${index}`, 10)); const before = structuredClone(originals);
    const values = originals.map((_, index) => [`한글 ${index}`, String(index)]);
    expect(pasteDrafts(originals, [name, hp], [0, 0], values)).toHaveLength(1000);
    values[499][1] = '정수 아님'; expect(() => pasteDrafts(originals, [name, hp], [0, 0], values)).toThrow('전체를 적용하지'); expect(originals).toEqual(before);
    const plan = planPasteOverflow(schema, originals.slice(0, 499), [name, hp], [0, 0], values)!;
    expect(plan).toMatchObject({ inputRows: 500, inputCells: 1000, existingRowCount: 499, proposedRowCount: 1 });
    expect(plan.errors).toEqual([{ inputRow: 500, columnId: 'col_hp', message: '정수를 입력해 주세요.' }]);
    expect(plan.rows[499].cells[1]).toEqual({ columnId: 'col_hp', columnLabel: 'col_hp', input: '정수 아님', value: null, error: '정수를 입력해 주세요.' });
    expect(originals).toEqual(before); expect(values[499]).toEqual(['한글 499', '정수 아님']);
  });
  it('rejects row/column overflow and read-only cells without truncating pasted values', () => {
    expect(() => pasteDrafts([rows[0]], [name], [0, 0], [['a'], ['b']])).toThrow('표시 범위를 넘');
    expect(() => pasteDrafts(rows, [name], [0, 0], [['a', 'b']])).toThrow('열 범위를');
    expect(() => pasteDrafts(rows, [{ ...name, editable: false }], [0, 0], [['a']])).toThrow('읽기 전용');
    expect(parseTsv('001\t한글\t\r\n002\t두 번째\t140\r\n')).toEqual([['001', '한글', ''], ['002', '두 번째', '140']]);
    const inputs = parseTsv('001\t한글\t\r\n002\t두 번째\t140\r\n');
    const plan = planPasteOverflow(schema, [rows[0]], schema.columns, [0, 0], inputs)!;
    expect(plan.rows.map(item => item.cells.map(cell => cell.input))).toEqual(inputs); expect(plan.rows[0].cells[2].error).toBe('정수를 입력해 주세요.');
    for (const start of [[-1, 0], [0, -1], [0.5, 0], [0, Number.NaN], [0, 2], [1, 0]] as const) expect(() => planPasteOverflow(schema, [rows[0]], [name], start, [['a'], ['b']])).toThrow('시작 셀');
    expect(() => planPasteOverflow(schema, [rows[0]], [name], [0, 0], [['a'], []])).toThrow('열 범위');
    expect(() => planPasteOverflow(schema, [rows[0]], [name], [0, 0], [['a', 'b'], ['c']])).toThrow('열 범위');
    expect(() => planPasteOverflow(schema, [rows[0]], [name, name], [0, 0], [['a', 'b'], ['c']])).toThrow('고정 ID');
    expect(() => planPasteOverflow(schema, [rows[0]], [column('col_foreign', 'text')], [0, 0], [['a'], ['b']])).toThrow('고정 ID');
    expect(() => planPasteOverflow(schema, [rows[0]], [name], [0, 0], Array.from({ length: 10001 }, () => ['a']))).toThrow('10,000셀');
    const bounded = planPasteOverflow(schema, [], [name], [0, 0], Array.from({ length: 10000 }, () => ['001']))!;
    expect(bounded).toMatchObject({ inputCells: 10000, inputRows: 10000, existingRowCount: 0, proposedRowCount: 10000, errors: [] });
    expect(bounded.rows.every(item => item.rowId === null && item.expectedRowDigest === null && item.missingRequiredColumns === bounded.rows[0].missingRequiredColumns)).toBe(true);
  });
  it('rejects an entire paste when an archived row is inside the displayed target range', () => {
    const originals = [rows[0], { ...rows[1], status: 'archived' as const }]; const before = structuredClone(originals);
    expect(() => pasteDrafts(originals, [name], [0, 0], [['새 입력'], ['보관 입력']])).toThrow('보관 행');
    expect(originals).toEqual(before);
    const readOnly = column('col_readonly', 'text', { editable: false }); const formula = column('col_formula', 'formula'); const displayed = [name, hp, readOnly, formula];
    const inputs = [['첫 행', 'wrong1', '원문1', '1'], ['보관 행', 'wrong2', '원문2', '2'], ['새 행', 'wrong3', '원문3', '3']];
    const plan = planPasteOverflow({ ...schema, columns: [...schema.columns, readOnly, formula] }, originals, displayed, [0, 0], inputs)!;
    expect(plan.errors).toHaveLength(10); expect(plan.errors.filter(item => item.columnId === 'col_hp').map(item => item.inputRow)).toEqual([1, 2, 3]);
    expect(plan.errors).toContainEqual({ inputRow: 2, columnId: null, message: '읽기 전용인 보관 행이 범위에 포함돼 있습니다.' });
    expect(plan.errors.filter(item => item.columnId === readOnly.id || item.columnId === formula.id)).toHaveLength(6);
    expect(plan.rows.map(item => item.cells.map(cell => cell.input))).toEqual(inputs); expect(originals).toEqual(before);
  });
  it('retains a failed cell buffer and the original row digest across draft updates', () => {
    const invalid = makeDraft(hp, rows[0], '오류 값'); const original = mergeDrafts({}, [invalid], rows);
    expect(original[cellKey('row_a', 'col_hp')].input).toBe('오류 값'); expect(() => draftPatches(original)).toThrow();
    const newer = { ...rows[0], digest: 'b'.repeat(64) }; const next = mergeDrafts(original, [makeDraft(hp, newer, '140')], rows);
    expect(draftPatches(next)).toEqual([{ row_id: 'row_a', column_id: 'col_hp', expected_row_digest: rows[0].digest, value: 140 }]);
    expect(original[cellKey('row_a', 'col_hp')].error).not.toBeNull();
  });
  it('removes a reverted draft and leaves original rows immutable', () => {
    const draft = mergeDrafts({}, [makeDraft(hp, rows[0], '140')], rows);
    expect(Object.keys(mergeDrafts(draft, [makeDraft(hp, rows[0], '100')], rows))).toHaveLength(0); expect(rows[0].values.col_hp).toBe(100);
  });
  it('displays an explicit null draft instead of falling back to the original cell value', () => {
    const nullable = { ...name, nullable: true }; const original = rows[0];
    const drafts = mergeDrafts({}, [makeDraft(nullable, original, null)], rows);
    expect(draftValue(original, name.id, drafts)).toBeNull();
    expect(draftValue(original, name.id, {})).toBe('한글 원문');
    expect(draftPatches(drafts)[0].value).toBeNull();
  });
  it('displays formula errors without replacing the failed result with a number or ordinary empty value', () => {
    const failed = { ...rows[0], errors: { col_result: { code: 'division_by_zero', message: '0으로 나눌 수 없습니다.' } } };
    expect(displayCell(failed, 'col_result', {})).toBe('오류: 0으로 나눌 수 없습니다.');
    expect(draftValue(failed, 'col_result', {})).toBeUndefined();
  });
});
describe('sheet creation and query controls', () => {
  it('builds regular typed columns with issued IDs and rejects malformed field settings', () => {
    const draft = { ...newColumn('상태', 'enum'), enumValues: '일반\n보스' }; expect(schemaColumns([draft], ['col_issued'])[0]).toMatchObject({ id: 'col_issued', kind: 'enum', constraints: { enum_values: ['일반', '보스'] } });
    expect(() => schemaColumns([{ ...draft, enumValues: '일반\n일반' }], ['col_one'])).toThrow();
    expect(() => schemaColumns([{ ...newColumn('체력', 'integer'), minimum: '10', maximum: '1' }], ['col_one'])).toThrow();
  });
  it('creates typed row inputs and an ID based multi-condition query', () => {
    const inputs = defaultInputs(schema); inputs.col_code = '001'; inputs.col_name = '한글'; inputs.col_hp = '120';
    expect(rowValues(schema, inputs)).toEqual({ col_code: '001', col_name: '한글', col_hp: 120 });
    expect(() => rowValues(schema, { ...inputs, col_name: null })).toThrow('값이 필요한');
    expect(filterTree(schema, [{ id: 'a', columnId: 'col_hp', op: 'lte', text: '120' }, { id: 'b', columnId: 'col_name', op: 'contains', text: '한글' }], 'all')).toEqual({ op: 'all', children: [{ op: 'lte', column_id: 'col_hp', value: 120 }, { op: 'contains', column_id: 'col_name', value: '한글' }] });
  });
});

describe('actual grid cell editor input boundary', () => {
  let container: HTMLDivElement; let root: Root; let props: SheetCellOverlayProps;
  beforeEach(() => {
    vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
    container = document.createElement('div'); document.body.append(container); root = createRoot(container);
    props = {
      value: { kind: GridCellKind.Text, data: '기존 원문', displayData: '기존 원문', allowOverlay: true }, column: name,
      onChange: next => { props = { ...props, value: next }; root.render(createElement(SheetCellOverlay, props)); },
      onFinishedEditing: vi.fn(), report: vi.fn(), isHighlighted: true, forceEditMode: false,
      target: { x: 0, y: 0, width: 220, height: 34 }, theme: getDefaultTheme(),
    };
  });
  afterEach(async () => { await act(async () => root.unmount()); container.remove(); vi.unstubAllGlobals(); });
  const input = () => container.querySelector<HTMLTextAreaElement>('textarea')!;
  it('keeps the first typed character and places the cursor after it', async () => {
    props = { ...props, initialValue: '한' }; await act(async () => root.render(createElement(SheetCellOverlay, props)));
    expect(input().value).toBe('한'); expect(input().selectionStart).toBe(1); expect(input().selectionEnd).toBe(1);
    expect(props.report).toHaveBeenCalledWith(true);
  });
  it('selects existing text for highlighted double-click editing and cancels with Escape', async () => {
    await act(async () => root.render(createElement(SheetCellOverlay, props)));
    expect(input().value).toBe('기존 원문'); expect(input().selectionStart).toBe(0); expect(input().selectionEnd).toBe('기존 원문'.length);
    await act(async () => input().dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })));
    expect(props.onFinishedEditing).toHaveBeenCalledWith(undefined);
  });
  it('does not finish during Korean composition and moves on Enter or Tab after composition', async () => {
    await act(async () => root.render(createElement(SheetCellOverlay, props)));
    await act(async () => { input().dispatchEvent(new CompositionEvent('compositionstart', { data: '한', bubbles: true })); input().dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', isComposing: true, keyCode: 229, bubbles: true })); });
    expect(props.onFinishedEditing).not.toHaveBeenCalled();
    await act(async () => { input().dispatchEvent(new CompositionEvent('compositionend', { data: '한', bubbles: true })); input().dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab', bubbles: true })); });
    expect(props.onFinishedEditing).toHaveBeenCalledWith(props.value, [1, 0]);
  });
});
