import type { FilterNode, SheetSchemaView } from './sheet';
import type { View } from '../../../packages/contracts/http-types';
import { t } from './i18n';
export type { View, SavedView, ViewList, ViewQueryResult } from '../../../packages/contracts/http-types';

export interface ViewRoute { projectId: string; viewId: string }
export function viewRoute(path: string): ViewRoute | null {
  const match = /^\/p\/([^/]+)\/views\/([^/]+)$/.exec(path);
  if (!match) return null;
  try {
    const projectId = decodeURIComponent(match[1]); const viewId = decodeURIComponent(match[2]);
    if (!/^[a-z]+_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(projectId) || !/^view_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(viewId)) return null;
    return { projectId, viewId };
  } catch { return null; }
}
export function viewUrl(projectId: string, viewId: string) {
  return `/p/${encodeURIComponent(projectId)}/views/${encodeURIComponent(viewId)}`;
}
export function visibleViewColumns(view: View, schema: SheetSchemaView['schema']): string[] {
  return view.visible_columns.length ? [...view.visible_columns] : schema.columns.map(column => column.id);
}
export function storedViewColumns(previous: View | null, schema: SheetSchemaView['schema'], visible: string[]): string[] {
  const all = schema.columns.map(column => column.id);
  if (previous && !previous.visible_columns.length && visible.length === all.length && visible.every((id, index) => id === all[index])) return [];
  return [...visible];
}
export function queryViewFilter(filter: View['filter']): FilterNode | null {
  if (!filter) return null;
  if ('children' in filter) return { op: filter.op === 'and' ? 'all' : 'any', children: filter.children.map(child => queryViewFilter(child)!) };
  return { ...filter };
}
export function storedViewFilter(filter: FilterNode | null): View['filter'] {
  if (!filter) return null;
  if ('children' in filter) return { op: filter.op === 'all' || filter.op === 'and' ? 'and' : 'or', children: filter.children.map(child => storedViewFilter(child)!) };
  if (filter.op === 'in') throw new Error(t('공유 보기는 목록 포함 조건을 지원하지 않습니다.'));
  return { op: filter.op, column_id: filter.column_id, value: filter.value ?? null };
}
export function viewDefinition(id: string, sheetId: string, title: string, filter: FilterNode | null, sort: View['sort'], columns: string[]): View {
  if (!title.trim()) throw new Error(t('보기 제목을 입력해 주세요.'));
  if (!columns.length) throw new Error(t('표시할 열을 하나 이상 선택해 주세요.'));
  return { id, sheet_id: sheetId, title: title.trim(), filter: storedViewFilter(filter), sort, visible_columns: columns };
}
export function sameViewDefinition(left: View, right: View): boolean {
  const stable = (value: unknown): string => {
    if (Array.isArray(value)) return `[${value.map(stable).join(',')}]`;
    if (value && typeof value === 'object') return `{${Object.entries(value).sort(([a], [b]) => a.localeCompare(b)).map(([key, item]) => `${JSON.stringify(key)}:${stable(item)}`).join(',')}}`;
    return JSON.stringify(value);
  };
  return stable(left) === stable(right);
}
export function viewFilterSummary(filter: View['filter'], schema: SheetSchemaView['schema']): string {
  if (!filter) return t('모든 행');
  if ('children' in filter) return `${filter.op === 'and' ? t('모든 조건') : t('하나 이상')} (${filter.children.map(child => viewFilterSummary(child, schema)).join(' · ')})`;
  const label = schema.columns.find(column => column.id === filter.column_id)?.label ?? filter.column_id;
  if (filter.op === 'is_null') return `${label}: ${filter.value === false ? t('값 있음') : t('값 없음')}`;
  const names = { eq: t('같음'), ne: t('다름'), lt: t('보다 작음'), lte: t('이하'), gt: t('보다 큼'), gte: t('이상'), contains: t('포함') };
  return `${label}: ${names[filter.op]} ${typeof filter.value === 'string' ? `“${filter.value}”` : String(filter.value)}`;
}
