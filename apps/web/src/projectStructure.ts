import { workspaceRequest } from './workspace';
import { t } from './i18n';
import type { ProjectStructure, StructureRelation, StructureResource } from '../../../packages/contracts/http-types';

export type { ProjectStructure, StructureRelation, StructureResource };
export type StructureScope = { projectId: string };

const fixedId = /^[a-z]+_[A-Za-z0-9][A-Za-z0-9_-]*$/;
const resourceKinds = new Set(['doc', 'sheet', 'asset', 'view']);
const relationKinds = new Set(['embed_media', 'embed_sheet', 'embed_view', 'link', 'cell_ref', 'related', 'view_of']);
const targetStates = new Set(['current', 'archived', 'moved', 'missing']);

/** A response that is not the structure contract; its message is shown as is. */
export class StructureFormatError extends Error {}

function record(value: unknown): value is Record<string, unknown> { return !!value && typeof value === 'object' && !Array.isArray(value); }

function validResource(value: unknown): value is StructureResource {
  return record(value) && typeof value.id === 'string' && fixedId.test(value.id) && resourceKinds.has(String(value.kind))
    && typeof value.title === 'string' && typeof value.module === 'string' && Array.isArray(value.tags)
    && value.tags.every(tag => typeof tag === 'string') && (value.status === null || typeof value.status === 'string')
    && (value.sheet_id === null || value.sheet_id === undefined || (typeof value.sheet_id === 'string' && fixedId.test(value.sheet_id)));
}

function validRelation(value: unknown): value is StructureRelation {
  return record(value) && relationKinds.has(String(value.kind)) && typeof value.source_id === 'string' && fixedId.test(value.source_id)
    && typeof value.target_id === 'string' && fixedId.test(value.target_id) && targetStates.has(String(value.target_state))
    && Number.isInteger(value.position) && Number(value.position) >= 0 && Number.isInteger(value.count) && Number(value.count) >= 1;
}

/** Rejects a response that is not the structure contract instead of drawing a wrong tree. */
export function validateStructure(value: unknown): ProjectStructure {
  if (!record(value) || !Number.isInteger(value.generation) || !Array.isArray(value.resources) || !Array.isArray(value.relations)
    || !Array.isArray(value.modules) || !['complete', 'unavailable'].includes(String(value.relations_state)) || !record(value.coverage)
    || !value.resources.every(validResource) || !value.relations.every(validRelation)) throw new StructureFormatError(t('프로젝트 구조 응답 형식을 확인하지 못했습니다.'));
  const ids = new Set<string>();
  for (const item of value.resources as StructureResource[]) {
    if (ids.has(item.id)) throw new StructureFormatError(t('프로젝트 구조에 같은 자료 ID가 두 번 있습니다.'));
    ids.add(item.id);
  }
  return value as unknown as ProjectStructure;
}

export async function readProjectStructure(scope: StructureScope, signal?: AbortSignal): Promise<ProjectStructure> {
  return validateStructure(await workspaceRequest<unknown>(scope, '/structure', { signal }));
}
