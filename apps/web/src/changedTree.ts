import type { GitChangedFile } from './gitChanges';
import type { TreeNode } from './projectTree';

export interface ChangedUnit {
  /** Resource ID when mapped to a resource, or `file:<path>` for unmapped files. */
  key: string;
  resource: GitChangedFile['resource'];
  title: string;
  files: GitChangedFile[];
  paths: string[];
  change: GitChangedFile['change'];
  /** The document's file name or folder changed (its content may have changed too). */
  renamed: boolean;
  externalLinkedPaths: string[];
}

export interface ChangedTreeResult {
  nodes: TreeNode[];
  orphanUnits: ChangedUnit[];
  unitsByResourceId: Map<string, ChangedUnit>;
  unitsByKey: Map<string, ChangedUnit>;
  /** Units in tree display order (then orphans), without duplicates. */
  orderedUnits: ChangedUnit[];
}

function summarizeChange(files: GitChangedFile[]): GitChangedFile['change'] {
  if (files.length && files.every(file => file.change === 'added')) return 'added';
  if (files.length && files.every(file => file.change === 'deleted')) return 'deleted';
  return 'modified';
}

/** Groups file changes by resource so each document is reviewed and selected together. */
export function groupChangedUnits(files: GitChangedFile[]): ChangedUnit[] {
  const buckets = new Map<string, GitChangedFile[]>();
  for (const file of files) {
    // The server names the document for both paths of a renamed or moved file (ADR 0126).
    // A document or asset deleted before a commit keeps its ID and HEAD title (ADR 0120 되살리기).
    const key = file.resource?.id ?? file.restorable?.id ?? `file:${file.path}`;
    const group = buckets.get(key);
    if (group) group.push(file);
    else buckets.set(key, [file]);
  }
  const units: ChangedUnit[] = [];
  for (const [key, group] of buckets) {
    const resource = group[0].resource;
    const paths = group.map(file => file.path);
    const own = new Set(paths);
    const external = new Set<string>();
    for (const file of group) {
      for (const linked of file.linked_paths) if (!own.has(linked)) external.add(linked);
    }
    units.push({
      key,
      resource,
      title: resource ? (resource.title || resource.id) : group.find(file => file.restorable)?.restorable?.title || group.find(file => file.restorable)?.restorable?.id || group[0].path,
      files: group,
      paths,
      change: summarizeChange(group),
      renamed: group.some(file => file.renamed_from !== null),
      externalLinkedPaths: [...external],
    });
  }
  return units;
}

/**
 * Prunes an arranged project tree to keep only folders and resources that have
 * uncommitted changes (or contain changed descendants). Any changed units whose
 * resource is absent from the tree (for example deleted or non-resource files)
 * are returned in `orphanUnits` so no pending change is ever hidden.
 */
export function buildChangedTree(arranged: TreeNode[], units: ChangedUnit[]): ChangedTreeResult {
  const unitsByResourceId = new Map<string, ChangedUnit>();
  const unitsByKey = new Map<string, ChangedUnit>();
  for (const unit of units) {
    unitsByKey.set(unit.key, unit);
    if (unit.resource) unitsByResourceId.set(unit.resource.id, unit);
  }
  const placed = new Set<string>();
  const orderedUnits: ChangedUnit[] = [];
  const pushOrdered = (unit: ChangedUnit) => {
    if (placed.has(unit.key)) return;
    placed.add(unit.key);
    orderedUnits.push(unit);
  };

  const prune = (nodes: TreeNode[]): { nodes: TreeNode[]; unitKeys: Set<string> } => {
    const kept: TreeNode[] = [];
    const found = new Set<string>();
    for (const node of nodes) {
      if (node.type === 'missing') continue;
      if (node.type === 'group') {
        const child = prune(node.children);
        if (!child.nodes.length) continue;
        child.unitKeys.forEach(key => found.add(key));
        kept.push({ ...node, count: child.unitKeys.size, children: child.nodes });
        continue;
      }
      const own = unitsByResourceId.get(node.resource.id);
      if (own) {
        found.add(own.key);
        pushOrdered(own);
      }
      const child = prune(node.children);
      child.unitKeys.forEach(key => found.add(key));
      if (!own && !child.nodes.length) continue;
      kept.push({ ...node, children: child.nodes });
    }
    return { nodes: kept, unitKeys: found };
  };

  const pruned = prune(arranged);
  const orphanUnits = units.filter(unit => !placed.has(unit.key));
  for (const unit of orphanUnits) orderedUnits.push(unit);
  return { nodes: pruned.nodes, orphanUnits, unitsByResourceId, unitsByKey, orderedUnits };
}

/** Files to show for a unit: a renamed document is one entry, so its old path's deletion is left out. */
export function displayedFiles(files: GitChangedFile[]): GitChangedFile[] {
  const replaced = new Set(files.flatMap(file => file.renamed_from ? [file.renamed_from] : []));
  return files.filter(file => file.change !== 'deleted' || !replaced.has(file.path));
}

/** Finds all pending files required by the selected resources and their linked save operations. */
export function expandUnitSelection(files: GitChangedFile[], selected: ReadonlySet<string>): Set<string> {
  const byPath = new Map(files.map(file => [file.path, file]));
  const byResource = new Map<string, string[]>();
  for (const file of files) {
    if (!file.resource) continue;
    const paths = byResource.get(file.resource.id);
    if (paths) paths.push(file.path);
    else byResource.set(file.resource.id, [file.path]);
  }

  const expandedResources = new Set<string>();
  const expanded = new Set<string>();
  const queue = [...selected];
  while (queue.length) {
    const path = queue.pop()!;
    if (expanded.has(path)) continue;
    expanded.add(path);
    const file = byPath.get(path);
    if (!file) continue;
    for (const linked of file.linked_paths) if (!expanded.has(linked)) queue.push(linked);
    if (file.resource && !expandedResources.has(file.resource.id)) {
      expandedResources.add(file.resource.id);
      for (const peer of byResource.get(file.resource.id) ?? []) if (!expanded.has(peer)) queue.push(peer);
    }
  }
  return expanded;
}

export function toggleUnitSelection(files: GitChangedFile[], selected: ReadonlySet<string>, unitPaths: string[]): Set<string> {
  const group = expandUnitSelection(files, new Set(unitPaths));
  const next = new Set(selected);
  const allChecked = unitPaths.every(path => selected.has(path));
  for (const path of group) if (allChecked) next.delete(path); else next.add(path);
  return next;
}
