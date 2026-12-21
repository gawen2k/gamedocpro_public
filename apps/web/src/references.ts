import { ApiError } from './apiError';
import { workspaceRequest } from './workspace';
import type { ReferenceItem, ReferenceQueryInput, ReferenceQueryResult, ReferenceTarget, SearchReference } from '../../../packages/contracts/http-types';
import { t } from './i18n';
export type { ReferenceItem, ReferenceQueryInput, ReferenceQueryResult, ReferenceTarget } from '../../../packages/contracts/http-types';

export type ReferenceScope = { projectId: string };
export type ReferenceDirection = ReferenceQueryInput['direction'] & string;
export type ReferenceKind = ReferenceItem['kind'];
export type ReferenceTargetState = ReferenceItem['target_state'];

export const referenceKinds: ReferenceKind[] = ['embed_media', 'embed_sheet', 'embed_view', 'link', 'cell_ref', 'related', 'view_of'];
export const referenceKindNames: Record<ReferenceKind, string> = {
  embed_media: t('미디어 삽입'), embed_sheet: t('시트 삽입'), embed_view: t('저장된 보기 삽입'), link: t('본문 링크'), cell_ref: t('시트 셀 참조'), related: t('연결 자료'), view_of: t('보기의 원본 시트'),
};
export const referenceTargetKindNames: Record<ReferenceTarget['target_kind'], string> = { doc: t('문서'), block: t('문서 블록'), sheet: t('시트'), row: t('행'), cell: t('셀'), asset: t('미디어'), view: t('저장된 보기', undefined, 'kind') };
export const referenceStateNames: Record<ReferenceTargetState, string> = { current: t('현재'), archived: t('보관됨'), moved: t('이동됨'), missing: t('대상을 찾을 수 없음') };
export const referenceDefaultLimit = 50;

const idPattern = /^[a-z]+_[A-Za-z0-9][A-Za-z0-9_-]*$/;
const digestPattern = /^[a-f0-9]{64}$/;
const targetKinds = Object.keys(referenceTargetKindNames);
const digestScopes = ['resource', 'block', 'row', 'schema'];
const groups = ['current', 'archived'];
const bad = (message = t('현재 프로젝트의 참조 결과를 확인할 수 없습니다. 다시 읽어 주세요.')) => new ApiError(message, 422);
const record = (value: unknown): value is Record<string, unknown> => !!value && typeof value === 'object' && !Array.isArray(value);
const count = (value: unknown, max = 1_000_000): value is number => typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 && value <= max;

export function validReferenceScope(value: unknown): value is ReferenceScope {
  if (!record(value)) return false;
  return typeof value.projectId === 'string' && /^proj_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(value.projectId);
}

/** The pinned place the panel is asked about. Selection narrows a document or sheet to one block, row or cell. */
export function referenceTarget(base: ReferenceTarget, selection: { blockId?: string | null; rowId?: string | null; columnId?: string | null } | null, selectionOnly: boolean): ReferenceTarget {
  if (!selectionOnly || !selection) return base;
  if (base.target_kind === 'doc' && selection.blockId) return { target_kind: 'block', resource_id: base.resource_id, block_id: selection.blockId };
  if (base.target_kind === 'sheet' && selection.rowId) return selection.columnId
    ? { target_kind: 'cell', resource_id: base.resource_id, row_id: selection.rowId, column_id: selection.columnId }
    : { target_kind: 'row', resource_id: base.resource_id, row_id: selection.rowId };
  return base;
}
export function referenceSelectionLabel(base: ReferenceTarget, selection: { blockId?: string | null; rowId?: string | null; columnId?: string | null } | null): string | null {
  if (!selection) return null;
  if (base.target_kind === 'doc' && selection.blockId) return t('선택한 블록 {id}', { id: selection.blockId });
  if (base.target_kind === 'sheet' && selection.rowId) return selection.columnId ? t('선택한 셀 {row} · {column}', { row: selection.rowId, column: selection.columnId }) : t('선택한 행 {id}', { id: selection.rowId });
  return null;
}
export function referenceInput(target: ReferenceTarget, direction: ReferenceDirection, limit = referenceDefaultLimit, cursor?: string): ReferenceQueryInput {
  if (!Number.isInteger(limit) || limit < 1 || limit > 100) throw bad(t('한 번에 표시할 참조 수를 확인해 주세요.'));
  if (cursor !== undefined && (!cursor.length || cursor.length > 4096)) throw bad(t('참조 목록의 다음 쪽 정보를 확인해 주세요.'));
  return { target, direction, scope: 'contained', archive: 'current_first', limit, ...(cursor ? { cursor } : {}) };
}
function sameTarget(left: ReferenceTarget, right: ReferenceTarget) {
  return left.target_kind === right.target_kind && (left.block_id ?? null) === (right.block_id ?? null) && (left.row_id ?? null) === (right.row_id ?? null) && (left.column_id ?? null) === (right.column_id ?? null)
    && (left.target_kind === 'block' || left.resource_id === right.resource_id);
}
function referenceLocation(value: unknown): value is NonNullable<ReferenceItem['target']> {
  return record(value) && targetKinds.includes(value.target_kind as string) && typeof value.resource_id === 'string' && idPattern.test(value.resource_id) && digestScopes.includes(value.digest_scope as string)
    && (value.observed_digest === null || (typeof value.observed_digest === 'string' && digestPattern.test(value.observed_digest)))
    && [value.block_id, value.row_id, value.column_id].every(id => id === null || (typeof id === 'string' && idPattern.test(id)));
}
function validItem(item: unknown): item is ReferenceItem {
  if (!record(item)) return false;
  return referenceKinds.includes(item.kind as ReferenceKind) && referenceLocation(item.source) && (item.target === null || referenceLocation(item.target))
    && typeof item.source_title === 'string' && typeof item.source_module === 'string' && typeof item.source_status === 'string' && groups.includes(item.source_group as string)
    && typeof item.target_id === 'string' && idPattern.test(item.target_id) && ['current', 'archived', 'moved', 'missing'].includes(item.target_state as string) && (item.target === null) === (item.target_state === 'missing')
    && typeof item.excerpt === 'string' && [...item.excerpt].length <= 200 && typeof item.count === 'number' && Number.isSafeInteger(item.count) && item.count >= 1;
}
function itemKey(item: ReferenceItem) {
  return JSON.stringify([item.kind, item.source.resource_id, item.source.block_id, item.source.row_id, item.source.column_id, item.target_id, item.target?.column_id ?? null]);
}
/** Re-validates the server answer in the client module; the panel never renders an unchecked list as complete. */
export function checkReferenceResult(input: ReferenceQueryInput, result: ReferenceQueryResult): ReferenceQueryResult {
  const limit = input.limit ?? referenceDefaultLimit;
  if (!record(result) || !referenceLocation(result.target) || !sameTarget(result.target, input.target as ReferenceTarget) || result.direction !== (input.direction ?? 'incoming') || result.scope !== (input.scope ?? 'contained')
      || typeof result.target_title !== 'string' || !groups.includes(result.target_group) || !Array.isArray(result.items) || result.items.length > limit || !result.items.every(validItem)
      || !count(result.total_count) || !count(result.returned_count) || !count(result.current_count) || !count(result.archived_count) || !count(result.generation, Number.MAX_SAFE_INTEGER)
      || result.returned_count !== result.items.length || result.total_count < result.returned_count || typeof result.has_more !== 'boolean'
      || !digestPattern.test(result.manifest_digest) || !digestPattern.test(result.query_digest)
      || !record(result.counts_by_kind) || Object.entries(result.counts_by_kind).some(([kind, value]) => !referenceKinds.includes(kind as ReferenceKind) || !count(value))
      || (result.has_more ? typeof result.next_cursor !== 'string' || !result.next_cursor.length || result.next_cursor.length > 4096 || !result.items.length || result.total_count <= result.returned_count : result.next_cursor !== null)
      || new Set(result.items.map(itemKey)).size !== result.items.length) throw bad();
  return result;
}
export async function runReferenceQuery(scope: ReferenceScope, input: ReferenceQueryInput, signal?: AbortSignal): Promise<ReferenceQueryResult> {
  const result = await workspaceRequest<ReferenceQueryResult>(scope, '/references/query', { ticket: { key: crypto.randomUUID(), body: input }, signal });
  return checkReferenceResult(input, result);
}
export function appendReferencePage(previous: ReferenceQueryResult, next: ReferenceQueryResult): ReferenceQueryResult {
  if (previous.manifest_digest !== next.manifest_digest || previous.query_digest !== next.query_digest || previous.generation !== next.generation || previous.total_count !== next.total_count)
    throw new ApiError(t('참조 대상이 변경됐습니다. 이전 목록을 유지했습니다. 다시 읽어 주세요.'), 412);
  const items = [...previous.items, ...next.items];
  if (items.length > next.total_count || new Set(items.map(itemKey)).size !== items.length || (next.has_more && next.next_cursor === previous.next_cursor))
    throw new ApiError(t('참조 목록의 쪽이 중복됐습니다. 이전 목록을 유지했습니다. 다시 읽어 주세요.'), 412);
  return { ...next, items, returned_count: items.length };
}
/** The other end of an item: where the user would go. Incoming lists sources, outgoing lists targets. */
export function referenceOpenTarget(direction: ReferenceDirection, item: ReferenceItem): SearchReference | null {
  const place = direction === 'incoming' ? item.source : item.target;
  if (!place || (direction === 'outgoing' && item.target_state === 'missing')) return null;
  return { ...place };
}
export function referenceHeading(direction: ReferenceDirection, item: ReferenceItem): string {
  if (direction === 'incoming') return item.source_title || item.source.resource_id;
  return `${referenceTargetKindNames[item.target?.target_kind ?? 'doc']} ${item.target_id}`;
}
/** Groups items by kind in the fixed kind order, keeping the server order inside each group. */
export function groupReferenceItems(items: ReferenceItem[]): { kind: ReferenceKind; items: ReferenceItem[] }[] {
  return referenceKinds.map(kind => ({ kind, items: items.filter(item => item.kind === kind) })).filter(group => group.items.length > 0);
}
export function referenceFailureKind(problem: unknown): 'denied' | 'changed' | 'source' | 'other' {
  if (!(problem instanceof ApiError)) return 'other';
  if ([401, 403, 404].includes(problem.status)) return 'denied';
  if (problem.status === 412) return 'changed';
  if (problem.status === 409) return 'source';
  return 'other';
}
