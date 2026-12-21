import type { ReferenceItem, ReferenceQueryInput, ReferenceQueryResult } from './references';
import type { ResolveResult } from './search';
import { documentRoute } from './workspace';

export const scope = { projectId: 'proj_' + '1'.repeat(32) };
export const digest = (char = 'a') => char.repeat(64);
export const response = (value: unknown, status = 200) => new Response(JSON.stringify(value), { status });
export function location(kind: 'doc' | 'block' | 'sheet' | 'asset' = 'doc', resource = 'doc_source', extra: Partial<ReferenceQueryResult['target']> = {}): ReferenceQueryResult['target'] {
  return { target_kind: kind, resource_id: resource, block_id: kind === 'block' ? 'blk_source' : null, row_id: null, column_id: null, digest_scope: kind === 'block' ? 'block' : 'resource', observed_digest: digest('b'), ...extra };
}
export function item(overrides: Partial<ReferenceItem> = {}): ReferenceItem {
  return { kind: 'link', source: location('block', 'doc_source'), source_title: '강화 규칙', source_module: 'system', source_status: 'draft', source_group: 'current', target: location('doc', 'doc_target'), target_id: 'doc_target', target_state: 'current', excerpt: '강화 비용은 비용 시트를 따른다.', count: 1, ...overrides };
}
export function result(input: ReferenceQueryInput, items: ReferenceItem[] = [item()], overrides: Partial<ReferenceQueryResult> = {}): ReferenceQueryResult {
  const target = input.target;
  const counts: Record<string, number> = {}; for (const entry of items) counts[entry.kind] = (counts[entry.kind] ?? 0) + 1;
  return {
    target: { target_kind: target.target_kind, resource_id: target.resource_id, block_id: target.block_id ?? null, row_id: target.row_id ?? null, column_id: target.column_id ?? null, digest_scope: 'resource', observed_digest: digest('c') },
    target_title: '대상 자료', target_group: 'current', direction: input.direction ?? 'incoming', scope: input.scope ?? 'contained', items,
    total_count: items.length, returned_count: items.length, current_count: items.length, archived_count: 0, counts_by_kind: counts, has_more: false, next_cursor: null,
    manifest_digest: digest('d'), query_digest: digest('e'), generation: 1, ...overrides,
  };
}
export function resolved(href = documentRoute(scope.projectId, 'doc_source', 'blk_source'), overrides: Partial<ResolveResult> = {}): ResolveResult {
  return { archived: false, current_digest: digest('b'), digest_scope: 'block', document_redirects: [], generation: 1, href, label: '강화 규칙', moved: false, observed_digest: digest('b'), stale: false, status: 'current', target: location('block', 'doc_source'), ...overrides };
}
