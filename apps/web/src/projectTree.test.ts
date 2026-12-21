import { afterEach, describe, expect, it } from 'vitest';
import { relation, resource, sample, structureOf } from './projectTree.testFixtures';
import { validateStructure } from './projectStructure';
import { ancestorKeys, buildTree, filterTree, groupPaths, keySeparator, nodeKeysFor, resourceUrl, sectionLinks, type TreeNode } from './projectTree';
import { moduleEmbedRules, presetStorageKey, readPreset, savePreset, statusEmbedRules, tagPathRules, type TreeRules } from './treeRules';

type Shape = string | [string, Shape[]];
function shape(nodes: TreeNode[]): Shape[] {
  return nodes.map(node => {
    const label = node.type === 'group' ? `📁${node.label}` : node.type === 'missing' ? `?${node.targetId}` : node.resource.id;
    return node.type !== 'missing' && node.children.length ? [label, shape(node.children)] : label;
  });
}

describe('T1 default module-embed rules (confirmed 2026-11-25)', () => {
  it('nests embedded sheets and media under each document and keeps loose ones in the module folder', () => {
    expect(shape(buildTree(sample, moduleEmbedRules).nodes)).toEqual([
      ['📁boss', [['doc_boss', ['asset_formula']]]],
      ['📁combat', [['doc_combat', ['sheet_monsters', 'asset_formula']], 'sheet_weapons']],
      ['📁growth', ['doc_growth']],
    ]);
  });
  it('gives each occurrence its own key while the resource ID stays fixed', () => {
    const tree = buildTree(sample, moduleEmbedRules);
    const keys = nodeKeysFor(tree.nodes, 'asset_formula');
    expect(keys).toHaveLength(2); expect(new Set(keys).size).toBe(2);
    expect(keys.every(key => key.endsWith(keySeparator + 'asset_formula'))).toBe(true);
    expect(ancestorKeys(keys[0]).map(key => key.split(keySeparator).at(-1))).toEqual(['g:boss', 'doc_boss']);
  });
  it('identifies resources by ID, not by title', () => {
    const twins = structureOf([resource('doc_a', 'doc', '같은 제목'), resource('doc_b', 'doc', '같은 제목'), resource('sheet_x', 'sheet', '표')],
      [relation('embed_sheet', 'doc_b', 'sheet_x')]);
    expect(shape(buildTree(twins, moduleEmbedRules).nodes)).toEqual([['📁combat', ['doc_a', ['doc_b', ['sheet_x']]]]]);
  });
  it('orders children by their position in the document and keeps a missing embed with its written ID', () => {
    const value = structureOf([resource('doc_a', 'doc', '문서'), resource('asset_z', 'asset', '가'), resource('sheet_y', 'sheet', '나')], [
      relation('embed_media', 'doc_a', 'asset_z', 3), relation('embed_sheet', 'doc_a', 'sheet_y', 1), relation('embed_sheet', 'doc_a', 'sheet_gone', 2, 'missing'),
    ]);
    expect(shape(buildTree(value, moduleEmbedRules).nodes)).toEqual([['📁combat', [['doc_a', ['sheet_y', '?sheet_gone', 'asset_z']]]]]);
  });
  it('places everything in folders when relations are unavailable', () => {
    const tree = buildTree(structureOf(sample.resources, [], true), moduleEmbedRules);
    expect(tree.relationsKnown).toBe(false);
    expect(shape(tree.nodes)).toEqual([['📁boss', ['doc_boss']], ['📁combat', ['doc_combat', 'sheet_monsters', 'sheet_weapons', 'asset_formula']], ['📁growth', ['doc_growth']]]);
  });
});

describe('T2 rule variations change only the client tree', () => {
  const variant = (change: Partial<TreeRules>) => shape(buildTree(sample, { ...moduleEmbedRules, ...change }).nodes);
  it('moves unattached resources to their own folder or hides them', () => {
    expect(variant({ unattached: 'own_group' })[1]).toEqual(['📁combat', [['📁문서에 연결되지 않은 자료', ['sheet_weapons']], ['doc_combat', ['sheet_monsters', 'asset_formula']]]]);
    const hidden = buildTree(sample, { ...moduleEmbedRules, unattached: 'hidden' });
    expect(nodeKeysFor(hidden.nodes, 'sheet_weapons')).toEqual([]); expect(hidden.hidden).toBe(1);
  });
  it('shows a shared child only under its first parent', () => {
    expect(nodeKeysFor(buildTree(sample, { ...moduleEmbedRules, multiParent: 'first' }).nodes, 'asset_formula')).toHaveLength(1);
  });
  it('can nest documents through links with cycle protection', () => {
    const cyclic = structureOf([resource('doc_a', 'doc', 'A'), resource('doc_b', 'doc', 'B')], [relation('link', 'doc_a', 'doc_b'), relation('link', 'doc_b', 'doc_a')]);
    expect(shape(buildTree(cyclic, { ...moduleEmbedRules, children: [{ relation: 'link', parent: 'source' }] }).nodes))
      .toEqual([['📁combat', [['doc_a', ['doc_b']], ['doc_b', ['doc_a']]]]]);
  });
  it('puts saved views under their sheet when view_of is a reverse child rule', () => {
    const value = structureOf([resource('sheet_monsters', 'sheet', '몬스터'), resource('view_bosses', 'view', '보스만')], [relation('view_of', 'view_bosses', 'sheet_monsters')]);
    expect(shape(buildTree(value, { ...moduleEmbedRules, children: [{ relation: 'view_of', parent: 'target' }] }).nodes))
      .toEqual([['📁combat', [['sheet_monsters', ['view_bosses']]]]]);
  });
  it('groups by status and by tag path without moving files', () => {
    expect(shape(buildTree(sample, statusEmbedRules).nodes).map(item => (Array.isArray(item) ? item[0] : item))).toEqual(['📁검토 중', '📁아이디어', '📁초안']);
    const tagged = structureOf([resource('doc_a', 'doc', 'A', 'combat', { tags: ['combat/boss', 'ui'] }), resource('doc_b', 'doc', 'B')], []);
    expect(groupPaths(tagPathRules, tagged.resources[0])).toEqual([['combat', 'boss'], ['ui']]);
    expect(shape(buildTree(tagged, tagPathRules).nodes)).toEqual([['📁combat', [['📁boss', ['doc_a']]]], ['📁ui', ['doc_a']], ['📁태그 없음', ['doc_b']]]);
  });
  it('hides or separates archived resources', () => {
    const value = structureOf([resource('doc_old', 'doc', '옛 문서', 'combat', { status: 'archived' }), resource('doc_new', 'doc', '새 문서')], []);
    expect(nodeKeysFor(buildTree(value, { ...moduleEmbedRules, archived: 'hide' }).nodes, 'doc_old')).toEqual([]);
    expect(shape(buildTree(value, { ...moduleEmbedRules, archived: 'own_group' }).nodes)).toEqual([['📁combat', ['doc_new']], ['📁보관됨', ['doc_old']]]);
  });
});

describe('T3 filter, links and validation', () => {
  it('keeps matches with their ancestors', () => {
    expect(shape(filterTree(buildTree(sample, moduleEmbedRules).nodes, '몬스터'))).toEqual([['📁combat', [['doc_combat', ['sheet_monsters']]]]]);
    expect(filterTree(buildTree(sample, moduleEmbedRules).nodes, '  ')).toHaveLength(3);
  });
  it('builds fixed-ID links for every kind and the secondary section links', () => {
    const scope = { projectId: 'proj_a' };
    expect(resourceUrl(scope, resource('doc_a', 'doc', 'A'))).toBe('/p/proj_a/docs/doc_a');
    expect(resourceUrl(scope, resource('sheet_a', 'sheet', 'A'))).toBe('/p/proj_a/sheets/sheet_a');
    expect(resourceUrl(scope, resource('asset_a', 'asset', 'A'))).toBe('/p/proj_a/assets/asset_a');
    expect(resourceUrl(scope, resource('view_a', 'view', 'A'))).toBe('/p/proj_a/views/view_a');
    expect(sectionLinks(scope).map(link => link.href)).toEqual(['/p/proj_a/docs', '/p/proj_a/sheets', '/p/proj_a/assets', '/p/proj_a/changes', '/p/proj_a/history']);
  });
  it('rejects a malformed or duplicated structure response', () => {
    expect(validateStructure(sample)).toBe(sample);
    expect(() => validateStructure({ ...sample, resources: [sample.resources[0], sample.resources[0]] })).toThrow('같은 자료 ID');
    expect(() => validateStructure({ ...sample, relations: [{ ...sample.relations[0], kind: 'unknown' }] })).toThrow();
    expect(() => validateStructure({ ...sample, resources: [{ ...sample.resources[0], id: '../doc' }] })).toThrow();
  });
});

describe('T4 saved preset choice', () => {
  afterEach(() => localStorage.clear());
  it('restores a known preset per project and falls back to the default otherwise', () => {
    expect(readPreset('proj_a')).toBe(moduleEmbedRules);
    savePreset('proj_a', tagPathRules);
    expect(readPreset('proj_a')).toBe(tagPathRules); expect(readPreset('proj_b')).toBe(moduleEmbedRules);
    localStorage.setItem(presetStorageKey('proj_a'), JSON.stringify({ id: 'tag-path', version: 99 }));
    expect(readPreset('proj_a')).toBe(moduleEmbedRules);
    localStorage.setItem(presetStorageKey('proj_a'), '{not json');
    expect(readPreset('proj_a')).toBe(moduleEmbedRules);
  });
});

describe('tree label order and folder display preferences', () => {
  it('orders titles numbers first, then English, then Korean, numeric-aware', async () => {
    const { compareLabels } = await import('./projectTree');
    expect(['한글 문서', 'Beta', '10 단계', 'alpha', '2 단계', '가나다', 'Zeta'].sort(compareLabels)).toEqual(['2 단계', '10 단계', 'alpha', 'Beta', 'Zeta', '가나다', '한글 문서']);
  });
  it('renames folders and reorders sibling folders without moving resources', async () => {
    const { applyFolderPrefs, moveFolder, renameFolder, emptyFolderPrefs } = await import('./projectTree');
    const nodes = buildTree(sample, moduleEmbedRules).nodes;
    const keys = nodes.filter(node => node.type === 'group').map(node => node.key);
    let prefs = renameFolder(emptyFolderPrefs, keys[1], '  전투  ', 'combat');
    prefs = moveFolder(prefs, '', keys, keys[2], keys[0]);
    expect(shape(applyFolderPrefs(nodes, prefs)).map(item => Array.isArray(item) ? item[0] : item)).toEqual(['📁growth', '📁boss', '📁전투']);
    expect(renameFolder(prefs, keys[1], 'combat', 'combat').names).toEqual({});
    expect(shape(applyFolderPrefs(nodes, emptyFolderPrefs))).toEqual(shape(nodes));
  });
  it('orders resources inside a folder by the saved item order (display only) and names module folders', async () => {
    const { applyFolderPrefs, moveItem, emptyFolderPrefs, folderModule } = await import('./projectTree');
    const nodes = buildTree(sample, moduleEmbedRules).nodes;
    const combat = nodes.find(node => node.type === 'group' && node.label === 'combat')!;
    if (combat.type !== 'group') throw new Error('combat folder');
    const ids = combat.children.flatMap(node => node.type === 'resource' ? [node.resource.id] : []);
    expect(ids).toEqual(['doc_combat', 'sheet_weapons']);
    const prefs = moveItem(emptyFolderPrefs, combat.key, ids, 'doc_combat', null);
    const arranged = applyFolderPrefs(nodes, prefs).find(node => node.key === combat.key)!;
    if (arranged.type !== 'group') throw new Error('combat folder');
    expect(arranged.children.flatMap(node => node.type === 'resource' ? [node.resource.id] : [])).toEqual(['sheet_weapons', 'doc_combat']);
    expect(folderModule(combat.key)).toBe('combat');
    expect(folderModule(combat.key + '\u001fg:sub')).toBeNull();
    expect(folderModule('\u001fg:(모듈 없음)')).toBeNull();
  });
});
