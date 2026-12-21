import { describe, expect, it } from 'vitest';
import { initialRows, parseTsv, patchCell, pasteCells } from './grid';

describe('ID based grid edits', () => {
  it('updates a sorted target by ID and preserves the source order', () => {
    const next = pasteCells(initialRows, ['row_guard', 'row_goblin', 'row_slime'], [1, 0], [['한글 수호자', '300']]);
    expect(next.map(row => row.row_id)).toEqual(initialRows.map(row => row.row_id));
    expect(next[2]).toMatchObject({ name: '한글 수호자', hp: 300 });
    expect(next[0]).toEqual(initialRows[0]);
    expect(initialRows[2].hp).toBe(240);
  });
  it('applies 1,000 cells atomically and rejects all when the last cell is invalid', () => {
    const rows = Array.from({ length: 500 }, (_, i) => ({ row_id: `row_${i}`, code: `MON_${i}`, name: '원본', hp: 10 }));
    const cells = rows.map((_, i) => [`한글 ${i}`, String(i)]);
    const before = structuredClone(rows);
    const changed = pasteCells(rows, rows.map(row => row.row_id), [1, 0], cells);
    expect(changed[499]).toMatchObject({ name: '한글 499', hp: 499 });
    expect(changed.filter(row => row.name.startsWith('한글'))).toHaveLength(500);
    cells[499][1] = 'not-an-integer';
    expect(() => pasteCells(rows, rows.map(row => row.row_id), [1, 0], cells)).toThrow();
    expect(rows).toEqual(before);
  });
  it.each([-1, 1.5, Number.MAX_SAFE_INTEGER + 1, NaN, Infinity, '20'])('rejects invalid numeric value %s', value => {
    expect(() => patchCell(initialRows, 'row_goblin', 2, value)).toThrow();
  });
  it('rejects range overflow and missing IDs without mutating source', () => {
    expect(() => pasteCells(initialRows, ['row_guard'], [1, 0], [['a', '1'], ['b', '2']])).toThrow();
    expect(() => pasteCells(initialRows, ['row_guard'], [2, 0], [['1', '2']])).toThrow();
    expect(() => patchCell(initialRows, 'row_missing', 1, 'x')).toThrow();
    expect(() => patchCell(initialRows, 'row_guard', 1, 42)).toThrow();
  });
  it('preserves empty cells and Korean text in CRLF TSV', () => {
    expect(parseTsv('MON_1\t한글\t120\r\nMON_2\t\t0\r\n')).toEqual([['MON_1', '한글', '120'], ['MON_2', '', '0']]);
  });
});
