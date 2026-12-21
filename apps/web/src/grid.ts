import type { Row } from './types';
import { t } from './i18n';

export const initialRows: Row[] = [
  { row_id: 'row_goblin', code: 'MON_001', name: t('고블린'), hp: 120 },
  { row_id: 'row_slime', code: 'MON_002', name: t('슬라임'), hp: 60 },
  { row_id: 'row_guard', code: 'MON_003', name: t('수호자'), hp: 240 },
];

export function patchCell(rows: Row[], rowId: string, column: number, value: string | number): Row[] {
  if (!rows.some(row => row.row_id === rowId)) throw new Error(t('행을 찾을 수 없습니다.'));
  if ((column === 0 || column === 1) && typeof value !== 'string') throw new Error(t('텍스트 열에는 문자열을 입력하세요.'));
  if (column === 2 && (typeof value !== 'number' || !Number.isSafeInteger(value) || value < 0)) {
    throw new Error(t('체력은 0 이상의 안전한 정수로 입력하세요.'));
  }
  if (column !== 0 && column !== 1 && column !== 2) throw new Error(t('허용되지 않은 열입니다.'));
  return rows.map(row => row.row_id === rowId
    ? { ...row, [(['code', 'name', 'hp'] as const)[column]]: value } : row);
}

// The displayed IDs are frozen before parsing. Validate all cells before returning any change.
export function pasteCells(rows: Row[], visibleIds: string[], start: readonly [number, number], cells: readonly (readonly string[])[]): Row[] {
  let next = rows;
  const [column, index] = start;
  if (!Number.isInteger(index) || !Number.isInteger(column) || index < 0 || column < 0 || index + cells.length > visibleIds.length) {
    throw new Error(t('기존 행 범위를 넘었습니다. 새 행 생성은 M3에서 연결합니다.'));
  }
  for (let offset = 0; offset < cells.length; offset++) {
    if (column + cells[offset].length > 3) throw new Error(t('열 범위를 넘었습니다.'));
    for (let cell = 0; cell < cells[offset].length; cell++) {
      const at = column + cell;
      const text = cells[offset][cell];
      if (at === 2 && !/^\d+$/.test(text)) throw new Error(t('체력 열에 정수가 아닌 값이 있습니다.'));
      next = patchCell(next, visibleIds[index + offset], at, at === 2 ? Number(text) : text);
    }
  }
  return next;
}

export function parseTsv(text: string): string[][] {
  const normalized = text.replace(/\r\n/g, '\n').replace(/\r/g, '\n');
  return normalized.replace(/\n$/, '').split('\n').map(row => row.split('\t'));
}
