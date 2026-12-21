import { documentRoute } from './workspace';
import { sheetUrl } from './sheet';
import { assetRoute } from './media';
import { viewUrl } from './views';
import { changesUrl, historyUrl } from './gitChanges';
import type { ProjectStructure, StructureResource, StructureScope } from './projectStructure';
import type { RelationKind, ResourceKind, TreeRules } from './treeRules';
import { t } from './i18n';

/** Separates path segments in node keys; IDs and folder labels never contain it. */
export const keySeparator = '\u001f';

export interface GroupNode { type: 'group'; key: string; label: string; count: number; children: TreeNode[] }
export interface ResourceNode { type: 'resource'; key: string; resource: StructureResource; via: RelationKind | null; children: TreeNode[] }
export interface MissingNode { type: 'missing'; key: string; targetId: string; via: RelationKind }
export type TreeNode = GroupNode | ResourceNode | MissingNode;
export interface ProjectTree { nodes: TreeNode[]; relationsKnown: boolean; hidden: number }

const kindOrder: Record<ResourceKind, number> = { doc: 0, sheet: 1, view: 2, asset: 3 };
const statusLabels: Record<string, string> = { idea: t('아이디어'), draft: t('초안'), review: t('검토 중'), approved: t('확정'), archived: t('보관됨') };
const noModule = t('(모듈 없음)');
const noTag = t('태그 없음');
const unattachedLabel = t('문서에 연결되지 않은 자료');
const archivedLabel = t('보관됨');
const lastLabels = new Set([noModule, noTag, unattachedLabel, archivedLabel]);
const collator = new Intl.Collator('ko', { numeric: true, sensitivity: 'base' });

/** Script class of a label's first character: digits, then Latin letters, then Hangul, then the rest. */
function scriptRank(text: string): number {
  const first = text.trim().normalize('NFC').charAt(0);
  if (/[0-9]/.test(first)) return 0;
  if (/[A-Za-z]/.test(first)) return 1;
  if (/[\u1100-\u11ff\u3130-\u318f\uac00-\ud7a3]/.test(first)) return 2;
  return 3;
}

/** Tree label order: numbers → English → Korean → others, numeric-aware within each class. */
export function compareLabels(left: string, right: string): number {
  return scriptRank(left) - scriptRank(right) || collator.compare(left, right);
}

export function statusLabel(status: string | null): string { return status ? statusLabels[status] ?? status : ''; }

function compareResources(rules: TreeRules) {
  return (left: StructureResource, right: StructureResource) =>
    (rules.itemOrder === 'kind_then_title' ? kindOrder[left.kind] - kindOrder[right.kind] : 0)
    || compareLabels(left.title, right.title) || (left.id < right.id ? -1 : left.id > right.id ? 1 : 0);
}

function levelSegments(level: TreeRules['levels'][number], resource: StructureResource): string[][] {
  if (level === 'none') return [[]];
  if (level === 'module') return [[resource.module || noModule]];
  if (level === 'status') return [[resource.kind === 'view' ? t('보기') : statusLabel(resource.status) || noModule]];
  const paths = [...new Set(resource.tags)].map(tag => tag.split('/').map(part => part.trim()).filter(Boolean)).filter(path => path.length);
  return paths.length ? paths : [[noTag]];
}

/** Every folder path a resource belongs to under the rules (a tag-path resource can have several). */
export function groupPaths(rules: TreeRules, resource: StructureResource): string[][] {
  if (rules.archived === 'own_group' && resource.status === 'archived') return [[archivedLabel]];
  let paths: string[][] = [[]];
  for (const level of rules.levels) paths = paths.flatMap(prefix => levelSegments(level, resource).map(segment => [...prefix, ...segment]));
  return paths;
}

interface Link { id: string; via: RelationKind; position: number; missing: boolean }

/** Pure: the same structure facts and rules always give the same tree. */
export function buildTree(structure: ProjectStructure, rules: TreeRules): ProjectTree {
  const order = compareResources(rules);
  const visible = structure.resources.filter(item => rules.includeKinds.includes(item.kind) && !(rules.archived === 'hide' && item.status === 'archived'));
  const byId = new Map(visible.map(item => [item.id, item]));
  const relationsKnown = structure.relations_state === 'complete';
  const sides = new Map(rules.children.map(rule => [rule.relation, rule.parent]));
  const childrenOf = new Map<string, Link[]>();
  const parentsOf = new Map<string, Link[]>();
  if (relationsKnown) {
    for (const relation of structure.relations) {
      const side = sides.get(relation.kind);
      if (!side) continue;
      const [parent, child] = side === 'source' ? [relation.source_id, relation.target_id] : [relation.target_id, relation.source_id];
      if (!byId.has(parent) || parent === child) continue;
      const missing = !byId.has(child);
      // A missing written target stays visible under its parent with the written ID; hidden kinds do not.
      if (missing && relation.target_state !== 'missing') continue;
      (childrenOf.get(parent) ?? childrenOf.set(parent, []).get(parent)!).push({ id: child, via: relation.kind, position: relation.position, missing });
      if (!missing) (parentsOf.get(child) ?? parentsOf.set(child, []).get(child)!).push({ id: parent, via: relation.kind, position: relation.position, missing: false });
    }
  }
  if (rules.multiParent === 'first') {
    for (const [child, parents] of parentsOf) {
      const [first] = [...parents].sort((left, right) => order(byId.get(left.id)!, byId.get(right.id)!));
      parentsOf.set(child, [first]);
      for (const other of parents) if (other.id !== first.id) childrenOf.set(other.id, (childrenOf.get(other.id) ?? []).filter(link => link.id !== child));
    }
  }

  const build = (resource: StructureResource, parentKey: string, via: RelationKind | null, ancestors: Set<string>, depth: number): ResourceNode => {
    const key = parentKey + keySeparator + resource.id;
    const trail = new Set(ancestors).add(resource.id);
    const links = depth >= rules.maxDepth ? [] : [...(childrenOf.get(resource.id) ?? [])]
      .filter(link => !trail.has(link.id))
      .sort((left, right) => left.position - right.position || (left.missing === right.missing
        ? (left.missing ? (left.id < right.id ? -1 : 1) : order(byId.get(left.id)!, byId.get(right.id)!)) : left.missing ? 1 : -1));
    const seen = new Set<string>();
    const children: TreeNode[] = [];
    for (const link of links) {
      if (seen.has(link.id)) continue;
      seen.add(link.id);
      children.push(link.missing
        ? { type: 'missing', key: key + keySeparator + link.id, targetId: link.id, via: link.via }
        : build(byId.get(link.id)!, key, link.via, trail, depth + 1));
    }
    return { type: 'resource', key, resource, via, children };
  };

  interface Folder { label: string; folders: Map<string, Folder>; items: StructureResource[] }
  const root: Folder = { label: '', folders: new Map(), items: [] };
  let hidden = 0;
  for (const resource of visible) {
    const isRoot = rules.rootKinds.includes(resource.kind) || !(parentsOf.get(resource.id)?.length);
    if (!isRoot) continue;
    const unattached = !rules.rootKinds.includes(resource.kind) && relationsKnown;
    if (unattached && rules.unattached === 'hidden') { hidden += 1; continue; }
    for (const path of groupPaths(rules, resource)) {
      const full = unattached && rules.unattached === 'own_group' ? [...path, unattachedLabel] : path;
      let folder = root;
      for (const label of full) {
        let next = folder.folders.get(label);
        if (!next) { next = { label, folders: new Map(), items: [] }; folder.folders.set(label, next); }
        folder = next;
      }
      folder.items.push(resource);
    }
  }
  const count = (folder: Folder): number => {
    const ids = new Set<string>();
    const walk = (current: Folder) => { current.items.forEach(item => ids.add(item.id)); current.folders.forEach(walk); };
    walk(folder);
    return ids.size;
  };
  const emit = (folder: Folder, parentKey: string): TreeNode[] => {
    const folders = [...folder.folders.values()].sort((left, right) =>
      Number(lastLabels.has(left.label)) - Number(lastLabels.has(right.label)) || compareLabels(left.label, right.label));
    const groups: TreeNode[] = folders.map(child => {
      const key = parentKey + keySeparator + 'g:' + child.label;
      return { type: 'group', key, label: child.label, count: count(child), children: emit(child, key) };
    });
    return [...groups, ...[...folder.items].sort(order).map(item => build(item, parentKey, null, new Set(), 0))];
  };
  return { nodes: emit(root, ''), relationsKnown, hidden };
}

export function resourceUrl(scope: StructureScope, resource: StructureResource): string {
  if (resource.kind === 'doc') return documentRoute(scope.projectId, resource.id);
  if (resource.kind === 'sheet') return sheetUrl(scope.projectId, resource.id);
  if (resource.kind === 'asset') return assetRoute(scope.projectId, resource.id);
  return viewUrl(scope.projectId, resource.id);
}

/** Keys of every node showing this resource (a multi-parent resource appears several times). */
export function nodeKeysFor(nodes: TreeNode[], resourceId: string): string[] {
  const found: string[] = [];
  const walk = (items: TreeNode[]) => items.forEach(node => {
    if (node.type === 'resource' && node.resource.id === resourceId) found.push(node.key);
    if (node.type !== 'missing') walk(node.children);
  });
  walk(nodes);
  return found;
}

/** Proper ancestor keys of a node key, nearest last. */
export function ancestorKeys(key: string): string[] {
  const parts = key.split(keySeparator);
  return parts.slice(1, -1).map((_, index) => parts.slice(0, index + 2).join(keySeparator));
}

function normalize(text: string): string { return text.normalize('NFC').toLocaleLowerCase('ko'); }

/** Keeps matching resources with their ancestors; a matching folder keeps its whole subtree. */
export function filterTree(nodes: TreeNode[], query: string): TreeNode[] {
  const needle = normalize(query.trim());
  if (!needle) return nodes;
  const visit = (items: TreeNode[]): TreeNode[] => items.flatMap((node): TreeNode[] => {
    if (node.type === 'missing') return node.targetId.toLowerCase().includes(needle) ? [node] : [];
    const label = node.type === 'group' ? node.label : `${node.resource.title} ${node.resource.id}`;
    if (normalize(label).includes(needle)) return [node];
    const children = visit(node.children);
    return children.length ? [{ ...node, children }] : [];
  });
  return visit(nodes);
}

/**
 * User display preferences, kept in this browser only: a folder's shown name, its place among
 * sibling folders and the order of resources inside a folder (`items`, resource IDs by parent
 * key). The originals (module, status, tags) stay as written.
 */
export interface FolderPrefs { names: Record<string, string>; order: Record<string, string[]>; items: Record<string, string[]> }
export const emptyFolderPrefs: FolderPrefs = { names: {}, order: {}, items: {} };
export const maxFolderName = 80;

/** The parent key of a node key (the empty string for top-level nodes). */
export function parentKey(key: string): string {
  return key.slice(0, Math.max(0, key.lastIndexOf(keySeparator)));
}

/**
 * Pure: renames folders, orders sibling folders by the saved order and the resources of a folder
 * by its saved item order (unknown ones after, in their built order). Resources stay after folders.
 */
export function applyFolderPrefs(nodes: TreeNode[], prefs: FolderPrefs, parent = ''): TreeNode[] {
  const saved = prefs.order[parent] ?? [];
  const rank = (node: TreeNode) => { const index = saved.indexOf(node.key); return index < 0 ? saved.length : index; };
  const items = prefs.items[parent] ?? [];
  const itemRank = (node: TreeNode) => { const index = node.type === 'resource' ? items.indexOf(node.resource.id) : -1; return index < 0 ? items.length : index; };
  const mapped = nodes.map((node, index) => ({ index, node: node.type === 'group'
    ? { ...node, label: prefs.names[node.key]?.trim() || node.label, children: applyFolderPrefs(node.children, prefs, node.key) }
    : node }));
  const groups = mapped.filter(item => item.node.type === 'group').sort((left, right) => rank(left.node) - rank(right.node) || left.index - right.index);
  const rest = mapped.filter(item => item.node.type !== 'group').sort((left, right) => itemRank(left.node) - itemRank(right.node) || left.index - right.index);
  return [...groups, ...rest].map(item => item.node);
}

/** Moves one resource before `beforeId` (or to the end) among a folder's resource IDs (display only). */
export function moveItem(prefs: FolderPrefs, parent: string, siblings: string[], id: string, beforeId: string | null): FolderPrefs {
  const order = siblings.filter(item => item !== id);
  const at = beforeId === null ? order.length : order.indexOf(beforeId);
  order.splice(at < 0 ? order.length : at, 0, id);
  return { ...prefs, items: { ...prefs.items, [parent]: order } };
}

/** The module a top-level folder of the module preset stands for, or `null` (no-module or other folders). */
export function folderModule(key: string): string | null {
  if (parentKey(key) !== '') return null;
  const marker = keySeparator + 'g:';
  if (!key.startsWith(marker)) return null;
  const label = key.slice(marker.length);
  return /^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$/.test(label) ? label : null;
}

/** Moves one folder before `beforeKey` (or to the end) among the given sibling folder keys. */
export function moveFolder(prefs: FolderPrefs, parent: string, siblings: string[], key: string, beforeKey: string | null): FolderPrefs {
  const order = siblings.filter(item => item !== key);
  const at = beforeKey === null ? order.length : order.indexOf(beforeKey);
  order.splice(at < 0 ? order.length : at, 0, key);
  return { ...prefs, order: { ...prefs.order, [parent]: order } };
}

/** Sets or clears (empty or the original label) a folder's shown name. */
export function renameFolder(prefs: FolderPrefs, key: string, name: string, original: string): FolderPrefs {
  const names = { ...prefs.names };
  const value = name.trim().slice(0, maxFolderName);
  if (!value || value === original) delete names[key]; else names[key] = value;
  return { ...prefs, names };
}

function folderPrefsKey(projectId: string, rules: TreeRules): string {
  return `gdp.tree-folders.v1:local:${projectId}:${rules.id}:${rules.version}`;
}

export function readFolderPrefs(projectId: string, rules: TreeRules): FolderPrefs {
  try {
    const value: unknown = JSON.parse(localStorage.getItem(folderPrefsKey(projectId, rules)) ?? 'null');
    if (!value || typeof value !== 'object') return emptyFolderPrefs;
    const record = value as { names?: unknown; order?: unknown; items?: unknown };
    const names = record.names && typeof record.names === 'object' && !Array.isArray(record.names)
      ? Object.fromEntries(Object.entries(record.names).filter((entry): entry is [string, string] => typeof entry[1] === 'string').slice(0, 500)) : {};
    const order = record.order && typeof record.order === 'object' && !Array.isArray(record.order)
      ? Object.fromEntries(Object.entries(record.order).filter((entry): entry is [string, string[]] => Array.isArray(entry[1]) && entry[1].every(item => typeof item === 'string')).slice(0, 500)) : {};
    const items = record.items && typeof record.items === 'object' && !Array.isArray(record.items)
      ? Object.fromEntries(Object.entries(record.items).filter((entry): entry is [string, string[]] => Array.isArray(entry[1]) && entry[1].every(item => typeof item === 'string')).slice(0, 500)) : {};
    return { names, order, items };
  } catch { return emptyFolderPrefs; }
}

export function saveFolderPrefs(projectId: string, rules: TreeRules, prefs: FolderPrefs): void {
  try { localStorage.setItem(folderPrefsKey(projectId, rules), JSON.stringify(prefs)); } catch { /* page-only state */ }
}

/** Secondary paths to the dedicated screens, kept in the tree's ⋯ menu (ADR 0108). */
export function sectionLinks(scope: StructureScope): { label: string; href: string }[] {
  return [
    { label: t('기획 문서 시작 화면'), href: documentRoute(scope.projectId) },
    { label: t('데이터 시트 작업 공간'), href: sheetUrl(scope.projectId) },
    { label: t('미디어 자료실'), href: assetRoute(scope.projectId) },
    { label: t('변경 사항'), href: changesUrl(scope.projectId) },
    { label: t('커밋 이력'), href: historyUrl(scope.projectId) },
  ];
}
