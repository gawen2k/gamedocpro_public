import { describe, expect, it } from 'vitest';
import { columnDraft, newColumn, schemaColumns } from './SheetForms';
import { formulaDraft } from './FormulaEditor';
import type { Column } from './sheet';
describe('column definition preservation', () => {
  it('retains omitted optional attributes and fixed IDs when an existing label alone changes', () => {
    const original: Column = { id: 'col_original', label: '원래', kind: 'text', description: '본문 아님', nullable: true, editable: true };
    const untouched = columnDraft(original); expect(schemaColumns([untouched], [original.id])).toEqual([original]);
    const changed = schemaColumns([{ ...untouched, label: '새 이름' }], [original.id])[0];
    expect(changed).toEqual({ ...original, label: '새 이름' }); expect(Object.hasOwn(changed, 'constraints')).toBe(false); expect(Object.hasOwn(changed, 'formula')).toBe(false);
  });
  it('preserves exact existing enum strings, order, descriptions, defaults and unrelated constraints', () => {
    const original: Column = { id: 'col_enum', label: '선택', kind: 'enum', description: '그대로', nullable: false, editable: false, unit: '회', default: ' foo ', constraints: { enum_values: [' foo ', 'bar'], unique: true }, formula: null };
    expect(schemaColumns([columnDraft(original)], [original.id])).toEqual([original]);
    expect(schemaColumns([{ ...columnDraft(original), description: '설명만 수정' }], [original.id])).toEqual([{ ...original, description: '설명만 수정' }]);
  });
  it('authors new formula columns using issued IDs while keeping their results read-only and unstored', () => {
    const first = newColumn('기본 체력', 'integer'); const computed = newColumn('증가 체력', 'formula');
    computed.formula = formulaDraft({ op: 'multiply', args: [{ op: 'column', column_id: first.key }, { op: 'literal', value: '1.1' }] });
    const result = schemaColumns([first, computed], ['col_hp', 'col_computed']);
    expect(result[1]).toMatchObject({ id: 'col_computed', kind: 'formula', editable: false, default: null, formula: { op: 'multiply', args: [{ op: 'column', column_id: 'col_hp' }, { op: 'literal', value: '1.1' }] } });
    expect(first.key).not.toBe('col_hp'); expect(computed.formula.op).toBe('multiply');
  });
  it('supports exact typed defaults, explicit decimal rounding, bounds, enum and reference constraints', () => {
    const decimal = { ...newColumn('비용', 'decimal'), scale: '6', rounding: 'half_up' as const, defaultValue: '9007199254740993.000001', unit: '골드' };
    expect(schemaColumns([decimal], ['col_cost'])[0]).toMatchObject({ default: '9007199254740993.000001', unit: '골드', constraints: { scale: 6, rounding: 'half_up' } });
    expect(schemaColumns([{ ...newColumn('승인', 'boolean'), defaultValue: 'false' }], ['col_enabled'])[0].default).toBe(false);
    expect(schemaColumns([{ ...newColumn('자료', 'ref'), refKind: 'row', defaultValue: 'row_one' }], ['col_ref'])[0]).toMatchObject({ default: 'row_one', constraints: { ref_kind: 'row' } });
  });
  it('refuses invalid definitions without dropping the authored input or inventing fixed IDs', () => {
    const invalid = { ...newColumn('체력', 'integer'), minimum: '100', maximum: '10' }; const before = structuredClone(invalid);
    expect(() => schemaColumns([invalid], ['col_hp'])).toThrow('최대값'); expect(invalid).toEqual(before);
    expect(() => schemaColumns([newColumn()], [])).toThrow('식별자');
    expect(() => schemaColumns([{ ...newColumn('비용', 'decimal'), scale: '29' }], ['col_cost'])).toThrow('0~28');
    expect(() => schemaColumns([{ ...newColumn('분류', 'enum'), enumValues: '하나\n하나' }], ['col_enum'])).toThrow('중복');
  });
});
