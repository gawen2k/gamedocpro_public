import type { ProjectStructure, StructureRelation, StructureResource } from './projectStructure';

const digest = '0'.repeat(64);
export function resource(id: string, kind: StructureResource['kind'], title: string, module = 'combat', extra: Partial<StructureResource> = {}): StructureResource {
  return { id, kind, title, module, status: kind === 'view' ? null : 'draft', tags: [], aliases: [], sheet_id: kind === 'view' ? 'sheet_monsters' : null, digest, ...extra };
}
export function relation(kind: StructureRelation['kind'], source: string, target: string, position = 0, state: StructureRelation['target_state'] = 'current'): StructureRelation {
  return { kind, source_id: source, target_id: target, target_state: state, position, count: 1 };
}
export function structureOf(resources: StructureResource[], relations: StructureRelation[], unavailable = false): ProjectStructure {
  return {
    generation: 1, manifest_digest: digest, module: null, modules: [], resources, relations: unavailable ? [] : relations,
    relations_state: unavailable ? 'unavailable' : 'complete',
    relations_issue: unavailable ? { code: 'reference_source_invalid', message: '문서 원문을 해석하지 못했습니다.' } : null,
    coverage: { partial: false, total_resources: resources.length, returned_resources: resources.length,
      total_relations: unavailable ? 0 : relations.length, returned_relations: unavailable ? 0 : relations.length, omitted_reason: null },
  };
}

/** The 2026-11-25 example: one doc embeds a sheet and media, a second doc shares the media, one sheet is loose. */
export const sample = structureOf([
  resource('doc_combat', 'doc', '전투 시스템 개요'),
  resource('doc_boss', 'doc', '보스 패턴: 서리 거인', 'boss', { status: 'review' }),
  resource('sheet_monsters', 'sheet', '몬스터 밸런스'),
  resource('sheet_weapons', 'sheet', '무기 계수 초안'),
  resource('asset_formula', 'asset', '피해 공식 도식.png'),
  resource('doc_growth', 'doc', '성장 곡선 메모', 'growth', { status: 'idea' }),
], [
  relation('embed_sheet', 'doc_combat', 'sheet_monsters', 1),
  relation('embed_media', 'doc_combat', 'asset_formula', 2),
  relation('embed_media', 'doc_boss', 'asset_formula', 0),
  relation('link', 'doc_boss', 'doc_combat', 1),
  relation('cell_ref', 'sheet_weapons', 'sheet_monsters'),
]);

/** A valid empty structure for workspace tests that do not exercise the tree. */
export const emptyStructure = structureOf([], []);
