import { useSavedResourceRefresh } from './savedResourceEvents';
import { useCallback, useEffect, useId, useMemo, useRef, useState, type DragEvent, type MouseEvent, type ReactNode } from 'react';
import { apiMessage } from './apiError';
import { readProjectStructure, StructureFormatError, type ProjectStructure, type StructureResource, type StructureScope } from './projectStructure';
import { ancestorKeys, applyFolderPrefs, keySeparator, buildTree, filterTree, folderModule, maxFolderName, moveFolder, moveItem, nodeKeysFor, parentKey, readFolderPrefs, renameFolder, resourceUrl, saveFolderPrefs, type FolderPrefs, type GroupNode, type TreeNode } from './projectTree';
import { expandedStorageKey, readPreset, savePreset, treePresets, type ResourceKind, type TreeRules } from './treeRules';
import BaseWorldSection from './BaseWorldSection';
import { t } from './i18n';
import './project-tree.css';

export interface NavigatorLink { label: string; href: string }
export interface ProjectNavigatorProps {
  scope: StructureScope;
  /** The resource open in the main area; every place it appears in the tree is marked. */
  currentId: string | null;
  onOpen: (event: MouseEvent<HTMLAnchorElement>, url: string) => void;
  /** Secondary paths (dedicated sheet/media screens) shown in the ⋯ menu. */
  links: NavigatorLink[];
  /** Changing this value re-reads the structure (for example after a list refresh). */
  refreshKey?: string | number | null;
  /**
   * Saves a document's move to another module folder (original module and file path, not
   * committed). Resolves `true` once saved. Without it documents only reorder inside a folder.
   */
  onMoveDocument?: (resource: StructureResource, module: string) => Promise<boolean>;
  /** Opens the project-wide 파일명 맞추기 dialog (ADR 0126); without it the menu has no entry. */
  onAlignFileNames?: () => void;
}

const maxOverrides = 500;
const kindLabels: Record<ResourceKind, string> = { doc: t('문서'), sheet: t('시트'), asset: t('미디어'), view: t('보기') };

export function TreeIcon({ kind }: { kind: ResourceKind | 'folder' | 'missing' }) {
  const paths: Record<string, ReactNode> = {
    folder: <path d="M3 7V5.5A2 2 0 0 1 5 3.5h5l2 3h7a2 2 0 0 1 2 2V19H3zM3 9h18" />,
    doc: <path d="M6 3.5h8l4 4V20H6zM14 3.5v4h4M9 12h6M9 16h6" />,
    sheet: <><rect x="3.5" y="3.5" width="17" height="17" rx="2" /><path d="M3.5 9h17M3.5 15h17M10 3.5v17" /></>,
    asset: <><rect x="3.5" y="4.5" width="17" height="15" rx="2" /><circle cx="9" cy="10" r="1.8" /><path d="m4 18 5-5 4 4 3-3 4 4" /></>,
    view: <><path d="M2.5 12s3.5-6.5 9.5-6.5S21.5 12 21.5 12 18 18.5 12 18.5 2.5 12 2.5 12Z" /><circle cx="12" cy="12" r="2.8" /></>,
    missing: <><circle cx="12" cy="12" r="8.5" /><path d="M12 8v5M12 16h.01" /></>,
  };
  return <svg className={`project-tree-icon project-tree-icon-${kind}`} width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">{paths[kind]}</svg>;
}
const Icon = TreeIcon;

function readOverrides(key: string): Record<string, boolean> {
  try {
    const value: unknown = JSON.parse(localStorage.getItem(key) ?? 'null');
    if (!value || typeof value !== 'object' || Array.isArray(value)) return {};
    return Object.fromEntries(Object.entries(value).filter((entry): entry is [string, boolean] => typeof entry[1] === 'boolean').slice(-maxOverrides));
  } catch { return {}; }
}

export default function ProjectNavigator({ scope, currentId, onOpen, links, refreshKey = null, onMoveDocument, onAlignFileNames }: ProjectNavigatorProps) {
  const [structure, setStructure] = useState<ProjectStructure | null>(null);
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(true);
  const [rules, setRules] = useState<TreeRules>(() => readPreset(scope.projectId));
  const storageKey = expandedStorageKey(scope.projectId, rules);
  const [overrides, setOverrides] = useState<Record<string, boolean>>(() => readOverrides(storageKey));
  const [query, setQuery] = useState('');
  const [folderPrefs, setFolderPrefs] = useState<FolderPrefs>(() => readFolderPrefs(scope.projectId, rules));
  const [renaming, setRenaming] = useState<{ key: string; original: string; value: string } | null>(null);
  const [dragging, setDragging] = useState<string | null>(null);
  /** Where a dragged folder would land: before or after this sibling folder. */
  const [dropHint, setDropHint] = useState<{ key: string; after: boolean } | null>(null);
  /** A document row being dragged: inside its folder it reorders (display), onto another module folder it moves. */
  const [draggingDoc, setDraggingDoc] = useState<{ key: string; id: string } | null>(null);
  const [docHint, setDocHint] = useState<{ key: string; place: 'before' | 'after' | 'into' } | null>(null);
  const [moving, setMoving] = useState<string | null>(null);
  const latest = useRef(0);

  const load = useCallback(async (signal?: AbortSignal) => {
    const ticket = ++latest.current;
    setLoading(true);
    try {
      const value = await readProjectStructure(scope, signal);
      if (ticket !== latest.current || signal?.aborted) return;
      setStructure(value); setError('');
    } catch (problem) {
      // Keep the last tree: a failed refresh must not hide what the user was navigating.
      if (ticket === latest.current && !signal?.aborted) setError(problem instanceof StructureFormatError ? problem.message : apiMessage(problem));
    } finally { if (ticket === latest.current && !signal?.aborted) setLoading(false); }
  }, [scope.projectId]);

  useEffect(() => { const controller = new AbortController(); void load(controller.signal); return () => controller.abort(); }, [load, refreshKey]);
  useEffect(() => {
    let timer: number | undefined;
    const saved = (event: Event) => {
      const detail: unknown = (event as CustomEvent).detail;
      const target = detail && typeof detail === 'object' && 'scope' in detail ? (detail as { scope: unknown }).scope : null;
      if (!target || typeof target !== 'object' || (target as StructureScope).projectId !== scope.projectId) return;
      window.clearTimeout(timer); timer = window.setTimeout(() => { void load(); }, 250);
    };
    window.addEventListener('gdp:operation-saved', saved);
    return () => { window.clearTimeout(timer); window.removeEventListener('gdp:operation-saved', saved); };
  }, [load, scope.projectId]);
  // Saves from an external MCP client or another tab arrive on the project event stream.
  useSavedResourceRefresh(scope, () => load());
  useEffect(() => { setOverrides(readOverrides(storageKey)); }, [storageKey]);
  useEffect(() => { setFolderPrefs(readFolderPrefs(scope.projectId, rules)); setRenaming(null); }, [scope.projectId, rules]);

  const tree = useMemo(() => structure ? buildTree(structure, rules) : null, [structure, rules]);
  const arranged = useMemo(() => tree ? applyFolderPrefs(tree.nodes, folderPrefs) : [], [tree, folderPrefs]);
  const shown = useMemo(() => filterTree(arranged, query), [arranged, query]);
  const currentKeys = useMemo(() => tree && currentId ? nodeKeysFor(tree.nodes, currentId) : [], [tree, currentId]);
  const forcedOpen = useMemo(() => new Set(currentKeys.flatMap(ancestorKeys)), [currentKeys]);
  const filtering = !!query.trim();

  const isOpen = (node: TreeNode) => filtering || forcedOpen.has(node.key) || (overrides[node.key] ?? node.type === 'group');
  const toggle = (node: TreeNode) => {
    setOverrides(previous => {
      // Re-insert the toggled key last so the oldest choices are dropped first.
      const next = { ...previous };
      delete next[node.key];
      next[node.key] = !isOpen(node);
      const trimmed = Object.fromEntries(Object.entries(next).slice(-maxOverrides));
      try { localStorage.setItem(storageKey, JSON.stringify(trimmed)); } catch { /* page-only state */ }
      return trimmed;
    });
  };
  const updateFolders = (next: FolderPrefs) => { setFolderPrefs(next); saveFolderPrefs(scope.projectId, rules, next); };
  /** The node list holding `key` in the arranged, unfiltered tree. */
  const siblingsOf = (key: string): TreeNode[] => {
    const find = (nodes: TreeNode[]): TreeNode[] | null => {
      if (nodes.some(node => node.key === key)) return nodes;
      for (const node of nodes) if (node.type !== 'missing') { const found = find(node.children); if (found) return found; }
      return null;
    };
    return find(arranged) ?? [];
  };
  /** Sibling folder keys in their shown order (from the arranged, unfiltered tree). */
  const siblingFolders = (key: string): string[] => {
    const parent = parentKey(key);
    return siblingsOf(key).filter((node): node is GroupNode => node.type === 'group' && parentKey(node.key) === parent).map(node => node.key);
  };
  /** Resource IDs shown directly in the same folder, in their shown order. */
  const siblingItems = (key: string): string[] => siblingsOf(key).flatMap(node => node.type === 'resource' && node.via === null ? [node.resource.id] : []);
  const shift = (key: string, step: -1 | 1) => {
    const siblings = siblingFolders(key); const index = siblings.indexOf(key); const target = index + step;
    if (index < 0 || target < 0 || target >= siblings.length) return;
    const before = step < 0 ? siblings[target] : siblings[target + 1] ?? null;
    updateFolders(moveFolder(folderPrefs, parentKey(key), siblings, key, before));
  };
  const canDrop = (target: string) => !!dragging && dragging !== target && parentKey(dragging) === parentKey(target);
  /** Upper half of a folder row drops before it, lower half after it (so the last place is reachable). */
  const dropAfter = (event: DragEvent<HTMLElement>) => { const box = event.currentTarget.getBoundingClientRect(); return event.clientY > box.top + box.height / 2; };
  const dropOn = (target: string, after: boolean) => {
    if (!dragging || !canDrop(target)) return;
    const siblings = siblingFolders(target);
    const before = after ? siblings[siblings.indexOf(target) + 1] ?? null : target;
    if (before === dragging) return;
    updateFolders(moveFolder(folderPrefs, parentKey(target), siblings, dragging, before));
  };
  const endDrag = () => { setDragging(null); setDropHint(null); };
  const moduleMoves = !!onMoveDocument && rules.levels.length === 1 && rules.levels[0] === 'module';
  const idOf = (key: string) => key.slice(key.lastIndexOf(keySeparator) + keySeparator.length);
  /** What dropping the dragged document on a row does: reorder in its folder, move to another module folder, or nothing. */
  const docTarget = (targetKey: string, isFolder: boolean): { kind: 'order' } | { kind: 'module'; module: string } | null => {
    if (!draggingDoc || moving || targetKey === draggingDoc.key) return null;
    const from = parentKey(draggingDoc.key);
    const folder = isFolder ? targetKey : parentKey(targetKey);
    if (folder === from) return isFolder ? null : { kind: 'order' };
    const module = moduleMoves ? folderModule(folder) : null;
    return module ? { kind: 'module', module } : null;
  };
  const endDocDrag = () => { setDraggingDoc(null); setDocHint(null); };
  const showDocHint = (key: string, place: 'before' | 'after' | 'into') => { if (docHint?.key !== key || docHint.place !== place) setDocHint({ key, place }); };
  const dropDoc = (targetKey: string, isFolder: boolean, after: boolean) => {
    const doc = draggingDoc; const target = docTarget(targetKey, isFolder);
    endDocDrag();
    if (!doc || !target) return;
    if (target.kind === 'order') {
      const siblings = siblingItems(targetKey); const targetId = idOf(targetKey);
      const before = after ? siblings[siblings.indexOf(targetId) + 1] ?? null : targetId;
      if (before !== doc.id) updateFolders(moveItem(folderPrefs, parentKey(targetKey), siblings, doc.id, before));
      return;
    }
    const resource = structure?.resources.find(item => item.id === doc.id);
    if (!resource || !onMoveDocument) return;
    setMoving(resource.title);
    void onMoveDocument(resource, target.module).then(moved => { if (moved) void load(); }).catch(() => undefined).finally(() => setMoving(null));
  };
  const originalLabel = (key: string) => key.slice(key.lastIndexOf(keySeparator) + keySeparator.length + 2);
  const finishRename = (save: boolean) => {
    if (save && renaming) updateFolders(renameFolder(folderPrefs, renaming.key, renaming.value, renaming.original));
    setRenaming(null);
  };
  const choose = (id: string) => {
    const preset = treePresets.find(item => item.id === id);
    if (!preset) return;
    savePreset(scope.projectId, preset); setRules(preset);
  };

  const resourceLink = (resource: StructureResource) => {
    const url = resourceUrl(scope, resource);
    return <a href={url} className="project-tree-link" aria-current={resource.id === currentId ? 'page' : undefined} title={`${kindLabels[resource.kind]} · ${resource.title}`} onClick={event => onOpen(event, url)}>
      <Icon kind={resource.kind} /><span className="project-tree-label">{resource.title}</span>
    </a>;
  };
  const render = (nodes: TreeNode[]): ReactNode => <ul className="project-tree-list">{nodes.map(node => {
    if (node.type === 'missing') return <li key={node.key}><div className="project-tree-row project-tree-missing"><span className="project-tree-caret-space" /><Icon kind="missing" /><span className="project-tree-label">{t('대상을 찾을 수 없음 · {id}', { id: node.targetId })}</span></div></li>;
    const open = isOpen(node);
    if (node.type === 'group') {
      const original = originalLabel(node.key);
      const hint = dropHint?.key === node.key ? (dropHint.after ? ' project-tree-drop-after' : ' project-tree-drop-before') : docHint?.key === node.key && docHint.place === 'into' ? ' project-tree-drop-into' : '';
      return <li key={node.key} className={`${dragging === node.key ? 'project-tree-dragging' : ''}${hint}`.trim() || undefined}>
        {renaming?.key === node.key
          ? <form className="project-tree-row project-tree-rename" onSubmit={event => { event.preventDefault(); finishRename(true); }}>
            <span className="project-tree-caret" aria-hidden="true">{open ? '▾' : '▸'}</span><Icon kind="folder" />
            <input autoFocus value={renaming.value} maxLength={maxFolderName} aria-label={t('{name} 폴더 표시 이름', { name: original })} onChange={event => setRenaming({ ...renaming, value: event.target.value })} onBlur={() => finishRename(true)} onKeyDown={event => { if (event.key === 'Escape') { event.preventDefault(); finishRename(false); } }} />
          </form>
          : <div className="project-tree-folder" draggable={!filtering} onDragStart={event => { setDragging(node.key); event.dataTransfer.effectAllowed = 'move'; event.dataTransfer.setData('text/plain', node.label); }} onDragEnd={endDrag} onDragOver={event => { if (draggingDoc) { if (docTarget(node.key, true)) { event.preventDefault(); event.dataTransfer.dropEffect = 'move'; showDocHint(node.key, 'into'); } return; } if (canDrop(node.key)) { event.preventDefault(); event.dataTransfer.dropEffect = 'move'; const after = dropAfter(event); if (dropHint?.key !== node.key || dropHint.after !== after) setDropHint({ key: node.key, after }); } }} onDragLeave={event => { if (!event.currentTarget.contains(event.relatedTarget as Node | null)) { setDropHint(hint => hint?.key === node.key ? null : hint); setDocHint(hint => hint?.key === node.key ? null : hint); } }} onDrop={event => { event.preventDefault(); if (draggingDoc) { dropDoc(node.key, true, false); return; } dropOn(node.key, dropAfter(event)); endDrag(); }}>
            <button type="button" className="project-tree-row project-tree-group" aria-expanded={open} aria-keyshortcuts="Alt+ArrowUp Alt+ArrowDown" title={t('{name} · 끌어서 순서 변경', { name: node.label === original ? node.label : t('{label} (원래 이름: {original})', { label: node.label, original }) })} onClick={() => toggle(node)} onKeyDown={event => { if (!filtering && event.altKey && (event.key === 'ArrowUp' || event.key === 'ArrowDown')) { event.preventDefault(); shift(node.key, event.key === 'ArrowUp' ? -1 : 1); } }}>
              <span className="project-tree-caret" aria-hidden="true">{open ? '▾' : '▸'}</span><Icon kind="folder" /><span className="project-tree-label">{node.label}</span>
            </button>
            <span className="project-tree-folder-actions">
              <button type="button" aria-label={t('{name} 폴더 이름 변경', { name: node.label })} title={t('폴더 이름 변경')} onClick={() => setRenaming({ key: node.key, original, value: node.label })}>✎</button>
            </span>
          </div>}
        {open && render(node.children)}
      </li>;
    }
    const movable = !filtering && node.via === null && node.resource.kind === 'doc';
    const docHintClass = docHint?.key === node.key && docHint.place !== 'into' ? ` project-tree-drop-${docHint.place}` : '';
    return <li key={node.key} className={`${draggingDoc?.key === node.key ? 'project-tree-dragging' : ''}${docHintClass}`.trim() || undefined}>
      <div className={`project-tree-row${node.via ? ' project-tree-child' : ''}${node.resource.status === 'archived' ? ' project-tree-archived' : ''}`}
        draggable={movable || undefined}
        onDragStart={movable ? event => { setDraggingDoc({ key: node.key, id: node.resource.id }); event.dataTransfer.effectAllowed = 'move'; event.dataTransfer.setData('text/plain', node.resource.title); } : undefined}
        onDragEnd={movable ? endDocDrag : undefined}
        onDragOver={event => { const target = docTarget(node.key, false); if (!target) return; event.preventDefault(); event.dataTransfer.dropEffect = 'move'; showDocHint(node.key, target.kind === 'module' ? 'into' : dropAfter(event) ? 'after' : 'before'); }}
        onDragLeave={event => { if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setDocHint(hint => hint?.key === node.key ? null : hint); }}
        onDrop={event => { if (!docTarget(node.key, false)) return; event.preventDefault(); dropDoc(node.key, false, dropAfter(event)); }}>
        {node.children.length
          ? <button type="button" className="project-tree-caret" aria-expanded={open} aria-label={open ? t('{title} 하위 자료 접기', { title: node.resource.title }) : t('{title} 하위 자료 펼치기', { title: node.resource.title })} onClick={() => toggle(node)}>{open ? '▾' : '▸'}</button>
          : <span className="project-tree-caret-space" />}
        {resourceLink(node.resource)}
      </div>
      {open && !!node.children.length && render(node.children)}
    </li>;
  })}</ul>;

  const presetGroup = useId();
  return <div className="project-tree">
    <div className="project-tree-tools">
      <input type="search" value={query} placeholder={t('트리에서 찾기')} aria-label={t('트리에서 찾기')} onChange={event => setQuery(event.target.value)} />
      <details className="project-tree-more">
        <summary aria-label={t('탐색 설정과 자료 공간')}>⋯</summary>
        <div className="project-tree-menu">
          <fieldset className="project-tree-presets"><legend>{t('묶음 기준')}</legend>{treePresets.map(item => <label key={item.id}><input type="radio" name={presetGroup} value={item.id} checked={rules.id === item.id} onChange={() => choose(item.id)} /><span>{item.label}</span></label>)}</fieldset>
          {(!!Object.keys(folderPrefs.names).length || !!Object.keys(folderPrefs.order).length || !!Object.keys(folderPrefs.items).length) && <button type="button" className="project-tree-reset" onClick={() => updateFolders({ names: {}, order: {}, items: {} })}>{t('폴더 이름·순서 기본값으로')}</button>}
          <p className="project-tree-note">{t('폴더 이름·순서와 같은 폴더 안 자료 순서는 이 브라우저의 표시 설정입니다.')} {moduleMoves ? t('문서를 다른 모듈 폴더로 끌어 놓으면 원본 모듈과 파일 위치가 바뀌며 커밋 전 변경으로 남습니다.') : t('원본의 모듈·태그 값은 바뀌지 않습니다.')}</p>
          {onAlignFileNames && <button type="button" className="project-tree-reset" onClick={event => { event.currentTarget.closest('details')?.removeAttribute('open'); onAlignFileNames(); }}>{t('문서 파일명 맞추기')}</button>}
          <nav aria-label={t('자료 공간')}>{links.map(link => <a key={link.href} href={link.href} onClick={event => onOpen(event, link.href)}>{link.label}</a>)}</nav>
        </div>
      </details>
    </div>
    {error && <p role="alert" className="project-tree-note project-tree-error">{tree ? `${t('최신 구조를 확인하지 못해 이전 트리를 표시합니다.')} ` : ''}{error}<button type="button" onClick={() => { void load(); }}>{t('다시 확인')}</button></p>}
    {tree && !tree.relationsKnown && <p role="status" className="project-tree-note">{t('자료 사이 연결을 확인하지 못해 모든 자료를 폴더에 표시합니다.')}{structure?.relations_issue ? ` ${structure.relations_issue.message}` : ''}</p>}
    {!tree && loading && <p role="status" className="project-tree-note">{t('프로젝트 구조를 불러오는 중…')}</p>}
    {moving && <p role="status" className="project-tree-note">{t('‘{title}’ 문서를 옮기는 중…', { title: moving })}</p>}
    <nav aria-label={t('프로젝트 탐색')} aria-busy={loading || undefined}>
      {tree && (shown.length ? render(shown) : <p className="project-tree-note">{filtering ? t('일치하는 자료가 없습니다.') : t('아직 자료가 없습니다.')}</p>)}
    </nav>
    <BaseWorldSection key={scope.projectId} scope={scope} query={query} refreshKey={refreshKey} onOpen={onOpen} />
  </div>;
}
