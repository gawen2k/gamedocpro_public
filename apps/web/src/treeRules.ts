import type { StructureRelation, StructureResource } from './projectStructure';
import { t } from './i18n';

/**
 * Declarative navigation tree rules (ADR 0108). The server returns structure facts only;
 * changing the tree shape means changing or adding a preset here, not the API or originals.
 */
export type ResourceKind = StructureResource['kind'];
export type RelationKind = StructureRelation['kind'];
export type GroupBy = 'module' | 'status' | 'tag_path' | 'none';

export interface ChildRule {
  /** Relation kind written in the originals. */
  relation: RelationKind;
  /** Which end of the relation becomes the parent node. */
  parent: 'source' | 'target';
}

export interface TreeRules {
  id: string;
  version: number;
  label: string;
  /** Grouping levels applied in order; each level adds folder nodes. */
  levels: GroupBy[];
  /** Kinds that are always placed in groups (never hidden as unattached). */
  rootKinds: ResourceKind[];
  /** Kinds shown at all. */
  includeKinds: ResourceKind[];
  /** Relations that make one resource a child of another. */
  children: ChildRule[];
  /** Where a non-root resource that is nobody's child goes. */
  unattached: 'in_group' | 'own_group' | 'hidden';
  /** A child of several parents appears under all of them or only the first. */
  multiParent: 'all' | 'first';
  archived: 'show' | 'hide' | 'own_group';
  itemOrder: 'kind_then_title' | 'title';
  /** Depth limit for nested children (cycle-safe either way). */
  maxDepth: number;
}

const embeds: ChildRule[] = [
  { relation: 'embed_sheet', parent: 'source' },
  { relation: 'embed_media', parent: 'source' },
  { relation: 'embed_view', parent: 'source' },
];

/** 2026-11-25 confirmed default: module folder → planning document → its embedded sheets/media/views. */
export const moduleEmbedRules: TreeRules = {
  id: 'module-embed', version: 1, label: t('모듈별'),
  levels: ['module'], rootKinds: ['doc'], includeKinds: ['doc', 'sheet', 'asset', 'view'],
  children: embeds, unattached: 'in_group', multiParent: 'all', archived: 'show',
  itemOrder: 'kind_then_title', maxDepth: 3,
};

export const statusEmbedRules: TreeRules = { ...moduleEmbedRules, id: 'status-embed', label: t('기획 상태별'), levels: ['status'] };

/** Virtual sub-folders from tags such as `combat/boss`, without moving files. */
export const tagPathRules: TreeRules = { ...moduleEmbedRules, id: 'tag-path', label: t('태그 경로별'), levels: ['tag_path'] };

export const treePresets: readonly TreeRules[] = [moduleEmbedRules, statusEmbedRules, tagPathRules];

const presetKey = 'gdp.tree-preset.v1';

export function presetStorageKey(projectId: string): string {
  return `${presetKey}:local:${projectId}`;
}

/** The saved preset only selects a known preset; unknown IDs or versions fall back to the default. */
export function readPreset(projectId: string): TreeRules {
  try {
    const value: unknown = JSON.parse(localStorage.getItem(presetStorageKey(projectId)) ?? 'null');
    if (value && typeof value === 'object' && 'id' in value && 'version' in value) {
      const found = treePresets.find(item => item.id === value.id && item.version === value.version);
      if (found) return found;
    }
  } catch { /* storage unavailable or invalid: default */ }
  return moduleEmbedRules;
}

export function savePreset(projectId: string, rules: TreeRules): void {
  try { localStorage.setItem(presetStorageKey(projectId), JSON.stringify({ id: rules.id, version: rules.version })); }
  catch { /* the choice stays for this page only */ }
}

export function expandedStorageKey(projectId: string, rules: TreeRules): string {
  return `gdp.tree-expanded.v1:local:${projectId}:${rules.id}@${rules.version}`;
}
