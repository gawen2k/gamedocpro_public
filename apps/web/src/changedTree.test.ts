import { describe, expect, it } from 'vitest';
import { buildChangedTree, displayedFiles, expandUnitSelection, groupChangedUnits, toggleUnitSelection } from './changedTree';
import type { GitChangedFile } from './gitChanges';
import { applyFolderPrefs, buildTree, type GroupNode, type ResourceNode } from './projectTree';
import { sample } from './projectTree.testFixtures';
import { moduleEmbedRules } from './treeRules';

const file = (path: string, patch: Partial<GitChangedFile> = {}): GitChangedFile => ({
  path,
  change: 'modified',
  size_bytes: 10,
  operation_ids: ['op_1'],
  linked_paths: [],
  saved: true,
  resource: null,
  same_as_head: false,
  renamed_from: null,
  restorable: null,
  first_saved_at: null,
  last_saved_at: null,
  saved_at_unknown: false,
  contributors: [],
  contributors_unknown: false,
  ...patch,
});

describe('document-unit changed tree', () => {
  it('keeps a document deleted before a commit as one unit with its ID and HEAD title', () => {
    const units = groupChangedUnits([
      file('docs/story/doc_old.md', { change: 'deleted', restorable: { kind: 'document', id: 'doc_old', title: '옛 기획' } }),
      file('assets/meta/asset_map.json', { change: 'deleted', restorable: { kind: 'media', id: 'asset_map', title: '' } }),
    ]);
    expect(units.map(unit => [unit.key, unit.title, unit.change])).toEqual([
      ['doc_old', '옛 기획', 'deleted'], ['asset_map', 'asset_map', 'deleted']]);
  });
  it('groups files by resource unit and summarizes moved/multi-file documents as modified', () => {
    const units = groupChangedUnits([
      file('docs/old/doc_combat.md', { change: 'deleted', linked_paths: ['docs/new/doc_combat.md'], resource: { id: 'doc_combat', kind: 'doc', title: '전투 시스템 개요' } }),
      file('docs/new/doc_combat.md', { change: 'added', linked_paths: ['docs/old/doc_combat.md'], renamed_from: 'docs/old/doc_combat.md', resource: { id: 'doc_combat', kind: 'doc', title: '전투 시스템 개요' } }),
      file('sheets/sheet_monsters/rows/01.jsonl', { change: 'added', resource: { id: 'sheet_monsters', kind: 'sheet', title: '몬스터 밸런스' } }),
      file('project.json', { change: 'modified', resource: null }),
    ]);
    expect(units.map(unit => [unit.key, unit.title, unit.change, unit.paths.length])).toEqual([
      ['doc_combat', '전투 시스템 개요', 'modified', 2],
      ['sheet_monsters', '몬스터 밸런스', 'added', 1],
      ['file:project.json', 'project.json', 'modified', 1],
    ]);
    expect(units[0].externalLinkedPaths).toEqual([]);
  });

  it('shows a renamed document once, whatever its file names are, and keeps its old path in the commit', () => {
    const resource = { id: 'doc_combat', kind: 'doc' as const, title: '전투 공식' };
    const before = 'docs/combat/doc_combat.md'; const after = 'docs/combat/전투 공식--combat.md';
    const [unit, ...rest] = groupChangedUnits([
      file(after, { change: 'added', linked_paths: [before], renamed_from: before, resource }),
      file(before, { change: 'deleted', linked_paths: [after], resource }),
    ]);
    expect(rest).toEqual([]);
    expect([unit.key, unit.title, unit.change, unit.renamed]).toEqual(['doc_combat', '전투 공식', 'modified', true]);
    expect(unit.paths).toEqual([after, before]);
    expect(displayedFiles(unit.files).map(item => item.path)).toEqual([after]);
    // A real deletion stays visible.
    expect(displayedFiles([file(before, { change: 'deleted', resource })])).toHaveLength(1);
  });

  it('prunes the existing project tree to show only folders and documents with changes, keeping custom folder names and order', () => {
    const built = buildTree(sample, moduleEmbedRules);
    const combatKey = built.nodes.find(node => node.type === 'group' && node.label === 'combat')!.key;
    const growthKey = built.nodes.find(node => node.type === 'group' && node.label === 'growth')!.key;
    const arranged = applyFolderPrefs(built.nodes, {
      names: { [combatKey]: '전투 모듈' },
      order: { '': [growthKey, combatKey] },
      items: {},
    });
    const units = groupChangedUnits([
      file('docs/combat/doc_combat.md', { resource: { id: 'doc_combat', kind: 'doc', title: '전투 시스템 개요' } }),
      file('docs/growth/doc_growth.md', { change: 'added', resource: { id: 'doc_growth', kind: 'doc', title: '성장 곡선 메모' } }),
      file('docs/deleted/doc_gone.md', { change: 'deleted', resource: { id: 'doc_gone', kind: 'doc', title: '삭제된 문서' } }),
    ]);
    const result = buildChangedTree(arranged, units);
    // Folder `boss` has no changes and is omitted; saved order (growth before combat) and custom name are preserved.
    const groups = result.nodes as GroupNode[];
    expect(groups.map(group => [group.label, group.count])).toEqual([['growth', 1], ['전투 모듈', 1]]);
    // Unchanged sibling `무기 계수 초안` in combat is omitted.
    const combatChildren = groups[1].children as ResourceNode[];
    expect(combatChildren.map(child => child.resource.title)).toEqual(['전투 시스템 개요']);
    // Deleted document missing from structure stays visible in orphanUnits.
    expect(result.orphanUnits.map(unit => unit.title)).toEqual(['삭제된 문서']);
    expect(result.orderedUnits.map(unit => unit.key)).toEqual(['doc_growth', 'doc_combat', 'doc_gone']);
  });

  it('keeps an unchanged parent document as an ancestor container when only its nested child changed', () => {
    const built = buildTree(sample, moduleEmbedRules);
    const units = groupChangedUnits([
      file('sheets/sheet_monsters/rows/01.jsonl', { resource: { id: 'sheet_monsters', kind: 'sheet', title: '몬스터 밸런스' } }),
    ]);
    const result = buildChangedTree(built.nodes, units);
    expect(result.nodes).toHaveLength(1);
    const combat = result.nodes[0] as GroupNode;
    expect(combat.label).toBe('combat');
    expect(combat.count).toBe(1);
    const parentDoc = combat.children[0] as ResourceNode;
    expect(parentDoc.resource.id).toBe('doc_combat');
    expect(result.unitsByResourceId.has('doc_combat')).toBe(false);
    expect((parentDoc.children[0] as ResourceNode).resource.id).toBe('sheet_monsters');
  });

  it('toggles all files of a document unit and transitively linked resources together', () => {
    const files = [
      file('docs/a/doc_1.md', { linked_paths: ['sheets/s1/rows/01.jsonl'], resource: { id: 'doc_1', kind: 'doc', title: '문서 1' } }),
      file('sheets/s1/rows/01.jsonl', { linked_paths: ['docs/a/doc_1.md'], resource: { id: 's1', kind: 'sheet', title: '시트 1' } }),
      file('sheets/s1/rows/02.jsonl', { resource: { id: 's1', kind: 'sheet', title: '시트 1' } }),
      file('docs/b/doc_2.md', { resource: { id: 'doc_2', kind: 'doc', title: '문서 2' } }),
    ];
    const all = new Set(files.map(item => item.path));
    const afterUncheck = toggleUnitSelection(files, all, ['docs/a/doc_1.md']);
    expect([...afterUncheck]).toEqual(['docs/b/doc_2.md']);
    const afterRecheck = toggleUnitSelection(files, afterUncheck, ['docs/a/doc_1.md']);
    expect([...afterRecheck].sort()).toEqual(files.map(item => item.path).sort());
    const expanded = expandUnitSelection(files, new Set(['sheets/s1/rows/02.jsonl']));
    expect([...expanded].sort()).toEqual(['docs/a/doc_1.md', 'sheets/s1/rows/01.jsonl', 'sheets/s1/rows/02.jsonl']);
  });
});
