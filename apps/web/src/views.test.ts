import { describe, expect, it } from 'vitest';
import { queryViewFilter, sameViewDefinition, storedViewColumns, storedViewFilter, viewDefinition, viewFilterSummary, viewRoute, viewUrl, visibleViewColumns, type View } from './views';
import type { SheetSchemaView } from './sheet';

const saved: View = { id: 'view_one', sheet_id: 'sheet_one', title: '보스 비교', filter: { op: 'and', children: [{ op: 'is_null', column_id: 'col_ref', value: false }, { op: 'or', children: [{ op: 'gte', column_id: 'col_hp', value: 120 }, { op: 'eq', column_id: 'col_code', value: '001' }] }] }, sort: [{ column_id: 'col_hp', direction: 'desc' }], visible_columns: ['col_hp', 'col_code'] };
const schema = { columns: [{ id: 'col_code' }, { id: 'col_hp' }, { id: 'col_ref' }] } as SheetSchemaView['schema'];

describe('saved view identity and source preservation', () => {
  it('round-trips canonical project-scoped view links without accepting escaped or wrong-kind IDs', () => {
    const url = new URL(viewUrl('project_one', 'view_one'), 'http://127.0.0.1');
    expect(viewRoute(url.pathname)).toEqual({ projectId: 'project_one', viewId: 'view_one' });
    for (const path of ['/p/project_one/views/sheet_one', '/p/%2fproject/views/view_one', '/p/project_one/views/%2e%2e', '/p/project_one/views/%']) expect(viewRoute(path)).toBeNull();
  });
  it('interprets legacy empty visible columns as all columns while retaining explicit ordered projections', () => {
    expect(visibleViewColumns({ ...saved, visible_columns: [] }, schema)).toEqual(['col_code', 'col_hp', 'col_ref']);
    expect(visibleViewColumns(saved, schema)).toEqual(['col_hp', 'col_code']);
    expect(() => viewDefinition(saved.id, saved.sheet_id, saved.title, null, [], [])).toThrow('하나 이상');
  });
  it('preserves legacy automatic all-column behavior through title, filter and sort updates and future schema additions', () => {
    const original = { ...saved, visible_columns: [] };
    const before = structuredClone(original);
    const visible = visibleViewColumns(original, schema);
    const next = viewDefinition(original.id, original.sheet_id, '제목과 조건 수정', { op: 'gte', column_id: 'col_hp', value: 140 }, [{ column_id: 'col_code', direction: 'asc' }], visible);
    next.visible_columns = storedViewColumns(original, schema, next.visible_columns);
    expect(next.visible_columns).toEqual([]);
    const expanded = { ...schema, columns: [...schema.columns, { ...schema.columns[0], id: 'col_new' }] };
    expect(visibleViewColumns(next, expanded)).toEqual(['col_code', 'col_hp', 'col_ref', 'col_new']);
    expect(original).toEqual(before);
  });
  it('stores explicit columns for new views and for deliberate hiding or reordering of legacy all columns', () => {
    const original = { ...saved, visible_columns: [] };
    expect(storedViewColumns(original, schema, ['col_hp', 'col_code', 'col_ref'])).toEqual(['col_hp', 'col_code', 'col_ref']);
    expect(storedViewColumns(original, schema, ['col_code', 'col_hp'])).toEqual(['col_code', 'col_hp']);
    expect(storedViewColumns(null, schema, ['col_code', 'col_hp', 'col_ref'])).toEqual(['col_code', 'col_hp', 'col_ref']);
    expect(storedViewColumns(saved, schema, ['col_code', 'col_hp', 'col_ref'])).toEqual(['col_code', 'col_hp', 'col_ref']);
  });
  it.each([false, true, null])('retains the legacy is_null value %s through query and back to source', value => {
    const filter = { op: 'is_null' as const, column_id: 'col_ref', value };
    expect(queryViewFilter(filter)).toEqual(filter);
    expect(storedViewFilter(queryViewFilter(filter))).toEqual(filter);
  });
  it('updates only a title while preserving nested original conditions, numeric types, leading zeros, sorting and hidden columns', () => {
    const before = structuredClone(saved);
    const next = viewDefinition(saved.id, saved.sheet_id, '이름만 변경', queryViewFilter(saved.filter), saved.sort, saved.visible_columns);
    expect(next).toEqual({ ...saved, title: '이름만 변경' }); expect(saved).toEqual(before);
  });
  it('preserves decimal strings and false independently of null when building a source filter', () => {
    expect(storedViewFilter({ op: 'all', children: [{ op: 'eq', column_id: 'col_rate', value: '2.00' }, { op: 'eq', column_id: 'col_flag', value: false }, { op: 'is_null', column_id: 'col_ref' }] })).toEqual({ op: 'and', children: [{ op: 'eq', column_id: 'col_rate', value: '2.00' }, { op: 'eq', column_id: 'col_flag', value: false }, { op: 'is_null', column_id: 'col_ref', value: null }] });
  });
  it('compares definitions by values rather than JSON key order but distinguishes visible-column order', () => {
    const reordered = { visible_columns: saved.visible_columns, sort: saved.sort, filter: saved.filter, title: saved.title, sheet_id: saved.sheet_id, id: saved.id };
    expect(sameViewDefinition(saved, reordered)).toBe(true);
    expect(sameViewDefinition(saved, { ...saved, visible_columns: [...saved.visible_columns].reverse() })).toBe(false);
  });
  it('describes existing nested filters without exposing editable raw JSON or flipping not-null semantics', () => {
    expect(viewFilterSummary(saved.filter, schema)).toContain('값 있음');
    expect(viewFilterSummary(saved.filter, schema)).toContain('001');
    expect(viewFilterSummary(saved.filter, schema)).toContain('하나 이상');
    expect(viewFilterSummary(null, schema)).toBe('모든 행');
  });
  it('does not silently store a query predicate the shared source format cannot represent', () => {
    expect(() => storedViewFilter({ op: 'in', column_id: 'col_code', values: ['001'] })).toThrow('지원하지');
    expect(() => viewDefinition(saved.id, saved.sheet_id, '   ', null, [], ['col_code'])).toThrow('제목');
  });
});
