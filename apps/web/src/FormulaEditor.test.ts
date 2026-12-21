import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { FormulaEditor, formulaDraft, formulaNode, formulaOperations, newFormula, type FormulaDraft, type FormulaNode } from './FormulaEditor';
let container: HTMLDivElement; let root: Root;
beforeEach(() => { vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true); container = document.createElement('div'); document.body.append(container); root = createRoot(container); });
afterEach(async () => { await act(async () => root.unmount()); container.remove(); vi.unstubAllGlobals(); });
describe('selected formula authoring', () => {
  it('round-trips every supported operation, nested references and typed literals without evaluating a result', () => {
    for (const op of Object.keys(formulaOperations) as (keyof typeof formulaOperations)[]) {
      const expression: FormulaNode = { op, args: [{ op: 'column', column_id: 'col_hp' }, { op: 'literal', value: op === 'round' ? 2 : '1.10' }] };
      expect(formulaNode(formulaDraft(expression))).toEqual(expression);
    }
    for (const value of [null, true, false, '', '0001', '0.10', 0, -7, 9007199254740991, 'row_one', 'col_hp', 'sheet_one']) expect(formulaNode(formulaDraft({ op: 'literal', value }))).toEqual({ op: 'literal', value });
  });
  it('maps only UI column keys to issued IDs and preserves external fixed references', () => {
    const expression = formulaDraft({ op: 'lookup', args: [{ op: 'literal', value: 'sheet_other' }, { op: 'column', column_id: 'draft_ref' }, { op: 'literal', value: 'col_cost' }] });
    expect(formulaNode(expression, { draft_ref: 'col_issued' })).toEqual({ op: 'lookup', args: [{ op: 'literal', value: 'sheet_other' }, { op: 'column', column_id: 'col_issued' }, { op: 'literal', value: 'col_cost' }] });
  });
  it('preserves exact decimal text and rejects float coercion, unsafe integers, missing choices and arbitrary operations', () => {
    expect(formulaNode({ ...newFormula(), op: 'literal', kind: 'decimal', text: '9007199254740993.000001' })).toEqual({ op: 'literal', value: '9007199254740993.000001' });
    for (const text of ['1.0', '1e2', '9007199254740992', ' 1', '1,000']) expect(() => formulaNode({ ...newFormula(), op: 'literal', kind: 'integer', text })).toThrow();
    expect(() => formulaNode({ key: 'choice', op: 'column', columnId: '' })).toThrow('열을 선택');
    expect(() => formulaNode({ key: 'bad', op: 'eval', args: [] } as unknown as FormulaDraft)).toThrow();
  });
  it('bounds nested and oversized expressions without flattening the authored input', () => {
    let value = newFormula(); for (let index = 0; index < 34; ++index) value = { key: String(index), op: 'coalesce', args: [value] };
    const snapshot = structuredClone(value); expect(() => formulaNode(value)).toThrow('너무 큽니다'); expect(value).toEqual(snapshot);
    expect(() => formulaNode({ key: 'many', op: 'add', args: Array.from({ length: 33 }, newFormula) })).toThrow('개수');
  });
  it('offers every operation and actual reference choices through fields instead of code or raw expression input', async () => {
    let value = formulaDraft({ op: 'lookup', args: [{ op: 'literal', value: 'row_one' }, { op: 'literal', value: 'col_cost' }] });
    const render = async () => { await act(async () => root.render(createElement(FormulaEditor, { value, columns: [{ id: 'col_ref', label: '참조 행' }], references: { sheets: [{ id: 'sheet_cost', title: '비용', columns: [{ id: 'col_cost', label: '비용 값' }], rows: [{ id: 'row_one', title: '강화 비용' }] }] }, onChange: next => { value = next; } }))); };
    await render(); const choices = [...container.querySelector<HTMLSelectElement>('[aria-label="계산식 구성"]')!.options].map(option => option.value);
    expect(choices).toEqual(['literal', 'column', ...Object.keys(formulaOperations)]); expect(container.textContent).toContain('비용 · 강화 비용'); expect(container.textContent).toContain('비용 · 비용 값');
    expect(container.querySelector('textarea')).toBeNull(); expect(container.querySelector('[aria-label*="AST"]')).toBeNull();
    await act(async () => { const input = container.querySelector<HTMLInputElement>('input[type=checkbox]')!; input.click(); });
    expect(value.op === 'lookup' && value.args.length).toBe(3);
  });
});
