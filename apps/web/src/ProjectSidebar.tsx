import { t } from './i18n';
import { useCallback, useEffect, useId, useRef, useState, type KeyboardEvent, type PointerEvent, type ReactNode } from 'react';
import { formatDate } from './apiError';
import type { ChangedUnit } from './changedTree';
import { changeLabels, maxCommitMessage, type GitScope } from './gitChanges';
import { TreeIcon } from './ProjectNavigator';
import type { TreeNode } from './projectTree';
import { clampSidebarWidth, maxSidebarWidth, MIN_SIDEBAR_WIDTH, useSidebarWidth, type SidebarResizeState } from './sidebarWidth';
import { useWorkspaceGit, type SidebarTab, type WorkspaceChangesState, type WorkspaceGitState, type WorkspaceHistoryState } from './useWorkspaceGit';
import type { GitStatus } from './workspace';
import { ChromeIcon, DrawerClose } from './WorkspaceChrome';
import { PanelTabs } from './workspacePanel';
import './git-changes.css';

export type { SidebarTab } from './useWorkspaceGit';
const tabs = [['tree', t('프로젝트'), 'folder'], ['changes', t('변경 사항'), 'changes'], ['history', t('커밋 이력'), 'history']] as const;

/**
 * Coordinates the left sidebar's 3 tabs (프로젝트 · 변경 사항 · 커밋 이력),
 * resizable width cache, and shared Git state for the in-place right-hand views.
 */
export function useSidebarTab(scope: GitScope, git: GitStatus | null, onCommitted?: () => void) {
  const [tab, setTab] = useState<SidebarTab>('tree');
  const resize = useSidebarWidth();
  const gitState = useWorkspaceGit(scope, git, tab, onCommitted);
  return {
    tab,
    setTab,
    gitShown: tab !== 'tree',
    resize,
    gitState,
  };
}

function SidebarChanges({ state, onSelectUnit }: { state: WorkspaceChangesState; onSelectUnit: () => void }) {
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>({});
  const messageId = useId();
  const { changes, changedTree, units, selected, chosenPaths, chosenUnitCount, allChecked, activeUnitKey, message, problem, busy, blocked, loading, error } = state;

  const isOpen = (key: string) => collapsed[key] !== true;
  const toggleOpen = (key: string) => setCollapsed(current => ({ ...current, [key]: !current[key] }));

  const renderUnitRow = (unit: ChangedUnit, kind: 'doc' | 'sheet' | 'asset' | 'view', child = false) => {
    const checked = unit.paths.every(path => selected.has(path));
    const partial = !checked && unit.paths.some(path => selected.has(path));
    const active = unit.key === activeUnitKey;
    const titleHint = unit.externalLinkedPaths.length > 0
      ? t('{title} · 함께 저장된 항목 {count}개와 같이 커밋', { title: unit.title, count: unit.externalLinkedPaths.length })
      : unit.title;
    return <div className={`project-tree-row sidebar-change-row${child ? ' project-tree-child' : ''}${active ? ' is-active' : ''}`}>
      <input
        type="checkbox"
        className="sidebar-change-check"
        aria-label={t('{title} 커밋에 포함', { title: unit.title })}
        checked={checked}
        disabled={state.busy}
        ref={input => { if (input) input.indeterminate = partial; }}
        onChange={() => state.toggleUnit(unit.paths)}
      />
      <button
        type="button"
        className="sidebar-change-item"
        aria-current={active ? 'true' : undefined}
        title={titleHint}
        onClick={() => { state.selectUnit(unit.key); onSelectUnit(); }}
      >
        <TreeIcon kind={kind} />
        <span className="project-tree-label">{unit.title}</span>
        <span className={`git-badge is-${unit.change}`}>{unit.renamed ? t('이름 변경') : changeLabels[unit.change]}</span>
      </button>
    </div>;
  };

  const renderNodes = (nodes: TreeNode[]): ReactNode => <ul className="project-tree-list">{nodes.map(node => {
    if (node.type === 'missing') return null;
    const open = isOpen(node.key);
    if (node.type === 'group') {
      return <li key={node.key}>
        <div className="project-tree-folder">
          <button type="button" className="project-tree-row project-tree-group" aria-expanded={open} onClick={() => toggleOpen(node.key)}>
            <span className="project-tree-caret" aria-hidden="true">{open ? '▾' : '▸'}</span>
            <TreeIcon kind="folder" />
            <span className="project-tree-label">{node.label}</span>
          </button>
        </div>
        {open && renderNodes(node.children)}
      </li>;
    }
    const unit = changedTree.unitsByResourceId.get(node.resource.id);
    if (!unit) {
      return <li key={node.key}>
        <div className={`project-tree-row sidebar-change-ancestor${node.via ? ' project-tree-child' : ''}`}>
          {node.children.length
            ? <button type="button" className="project-tree-caret" aria-expanded={open} aria-label={`${node.resource.title} ${open ? t('하위 자료 접기') : t('하위 자료 펼치기')}`} onClick={() => toggleOpen(node.key)}>{open ? '▾' : '▸'}</button>
            : <span className="project-tree-caret-space" />}
          <span className="sidebar-change-ancestor-label" title={node.resource.title}><TreeIcon kind={node.resource.kind} /><span className="project-tree-label">{node.resource.title}</span></span>
        </div>
        {open && !!node.children.length && renderNodes(node.children)}
      </li>;
    }
    return <li key={node.key}>
      <div className="sidebar-change-node">
        {node.children.length
          ? <button type="button" className="project-tree-caret" aria-expanded={open} aria-label={`${node.resource.title} ${open ? t('하위 자료 접기') : t('하위 자료 펼치기')}`} onClick={() => toggleOpen(node.key)}>{open ? '▾' : '▸'}</button>
          : null}
        {renderUnitRow(unit, node.resource.kind, !!node.via)}
      </div>
      {open && !!node.children.length && renderNodes(node.children)}
    </li>;
  })}</ul>;

  return <div className="sidebar-changes">
    <div className="sidebar-changes-tools">
      <label className="git-check-all sidebar-check-all">
        <input type="checkbox" checked={allChecked} disabled={!units.length || busy} onChange={state.toggleAll} />
        <span>{t('모두 선택')}</span>
      </label>
      <span className="git-muted">{t('{count}개 선택', { count: chosenUnitCount })}</span>
    </div>
    {error && <div role="alert" className="project-tree-note project-tree-error sidebar-changes-alert">
      {error}
    </div>}
    {blocked && <p className="doc-warning sidebar-changes-alert" role="alert">{t('원본이나 Git에 외부 변경이 있어 지금은 커밋할 수 없습니다.')}</p>}
    <div className="sidebar-changes-scroll">
      {loading && !changes ? <p role="status" className="project-tree-note">{t('변경 사항을 불러오는 중…')}</p>
        : changes && !units.length ? <p className="project-tree-note">{t('커밋 전 변경이 없습니다.')}</p>
        : changes && <nav className="sidebar-changes-tree" aria-label={t('커밋 전 변경 목록')}>
          {changedTree.nodes.length > 0 && renderNodes(changedTree.nodes)}
          {changedTree.orphanUnits.length > 0 && (
            changedTree.nodes.length > 0 ? <ul className="project-tree-list sidebar-changes-orphans">
              <li>
                <div className="project-tree-folder">
                  <button type="button" className="project-tree-row project-tree-group" aria-expanded={isOpen('__orphans__')} onClick={() => toggleOpen('__orphans__')}>
                    <span className="project-tree-caret" aria-hidden="true">{isOpen('__orphans__') ? '▾' : '▸'}</span>
                    <TreeIcon kind="folder" />
                    <span className="project-tree-label">{t('기타 변경')}</span>
                  </button>
                </div>
                {isOpen('__orphans__') && <ul className="project-tree-list">
                  {changedTree.orphanUnits.map(unit => <li key={unit.key}>{renderUnitRow(unit, unit.resource?.kind ?? 'doc')}</li>)}
                </ul>}
              </li>
            </ul> : <ul className="project-tree-list">
              {changedTree.orphanUnits.map(unit => <li key={unit.key}>{renderUnitRow(unit, unit.resource?.kind ?? 'doc')}</li>)}
            </ul>
          )}
        </nav>}
    </div>
    {changes && units.length > 0 && <form className="sidebar-commit-form" onSubmit={event => { event.preventDefault(); void state.submit(); }}>
      <label htmlFor={messageId}>{t('커밋 메시지')}</label>
      <textarea
        id={messageId}
        value={message}
        rows={3}
        maxLength={maxCommitMessage + 200}
        placeholder={t('무엇을 바꿨는지 짧게 적어 주세요')}
        onChange={event => state.setMessage(event.target.value)}
      />
      <div className="git-commit-row">
        <small className={message.trim().length > maxCommitMessage ? 'is-warn' : ''}>{message.trim() && problem ? problem : `${message.trim().length}/${maxCommitMessage}`}</small>
        <button type="submit" className="doc-primary git-commit-button" disabled={!chosenPaths.length || !!problem || loading || busy || blocked}>
          {busy ? t('커밋하는 중…') : t('커밋 ({count}개)', { count: chosenUnitCount })}
        </button>
      </div>
    </form>}
  </div>;
}

function SidebarHistory({ state, onSelectCommit }: { state: WorkspaceHistoryState; onSelectCommit: () => void }) {
  const { commits, cursor, loading, error, selectedOid } = state;
  return <div className="sidebar-history">
    <div className="sidebar-changes-tools">
      <span className="sidebar-history-title">{t('커밋 이력')}{commits.length > 0 && <small>{t('{count}개{more}', { count: commits.length, more: cursor ? '+' : '' })}</small>}</span>
    </div>
    {error && <div role="alert" className="project-tree-note project-tree-error sidebar-changes-alert">
      {error}
    </div>}
    <div className="sidebar-changes-scroll">
      {!commits.length && loading ? <p role="status" className="project-tree-note">{t('커밋 이력을 불러오는 중…')}</p>
        : !commits.length && !error ? <p className="project-tree-note">{t('아직 커밋이 없습니다.')}</p>
        : <ol className="sidebar-history-list" aria-label={t('커밋 목록')}>
          {commits.map(commit => {
            const active = commit.oid === selectedOid;
            return <li key={commit.oid}>
              <button type="button" className="sidebar-history-item" aria-current={active ? 'true' : undefined} onClick={() => { state.selectCommit(commit.oid); onSelectCommit(); }}>
                <strong className="sidebar-history-subject">{commit.subject}</strong>
                <small><time dateTime={commit.committed_at}>{formatDate(commit.committed_at)}</time> · {t('수정자 {names}', { names: [...commit.contributors, ...(commit.contributors_unknown ? [t('확인 불가', undefined, 'unknown')] : [])].join(', ') || t('확인 불가', undefined, 'unknown') })} · {t('파일 {count}개', { count: commit.changed_files })} · <code>{commit.short_oid}</code></small>
              </button>
            </li>;
          })}
        </ol>}
      {cursor && <button type="button" className="git-button sidebar-history-more" disabled={loading} onClick={() => { void state.loadMore(); }}>
        {loading ? t('불러오는 중…') : t('이전 커밋 더 보기')}
      </button>}
    </div>
  </div>;
}

interface ProjectSidebarProps {
  label: string;
  pendingCount: number;
  expanded: boolean;
  drawerOpen: boolean;
  onToggle: () => void;
  onCloseDrawer: () => void;
  tab: SidebarTab;
  onTabChange: (tab: SidebarTab) => void;
  gitState: WorkspaceGitState;
  resize: SidebarResizeState;
  actions?: ReactNode;
  treeRefresh?: { run: () => Promise<void>; disabled: boolean };
  children?: ReactNode;
}

export default function ProjectSidebar({
  label, pendingCount, expanded, drawerOpen, onToggle, onCloseDrawer, tab, onTabChange, gitState, resize, actions, treeRefresh, children,
}: ProjectSidebarProps) {
  const id = useId();
  const dragCleanup = useRef<(() => void) | null>(null);

  useEffect(() => () => { dragCleanup.current?.(); }, []);

  const startResize = useCallback((event: PointerEvent<HTMLDivElement>) => {
    if (event.button !== 0 || !expanded) return;
    event.preventDefault();
    const target = event.currentTarget;
    try { target.setPointerCapture(event.pointerId); } catch { /* unsupported in tests */ }
    const startX = event.clientX;
    let latest = resize.width;
    resize.setResizing(true);

    const onMove = (moveEvent: globalThis.PointerEvent) => {
      latest = resize.previewWidth(resize.width + moveEvent.clientX - startX);
    };
    const stop = () => {
      dragCleanup.current = null;
      window.removeEventListener('pointermove', onMove);
      window.removeEventListener('pointerup', stop);
      window.removeEventListener('pointercancel', stop);
      try { target.releasePointerCapture(event.pointerId); } catch { /* ignore */ }
      resize.setResizing(false);
      resize.commitWidth(latest);
    };
    dragCleanup.current?.();
    dragCleanup.current = stop;
    window.addEventListener('pointermove', onMove);
    window.addEventListener('pointerup', stop);
    window.addEventListener('pointercancel', stop);
  }, [expanded, resize]);

  const onResizeKey = (event: KeyboardEvent<HTMLDivElement>) => {
    if (event.key === 'ArrowLeft') { event.preventDefault(); resize.commitWidth(resize.width - 16); }
    else if (event.key === 'ArrowRight') { event.preventDefault(); resize.commitWidth(resize.width + 16); }
    else if (event.key === 'Home') { event.preventDefault(); resize.resetWidth(); }
  };

  const viewportWidth = typeof window === 'undefined' ? 1280 : window.innerWidth;
  const maxWidth = maxSidebarWidth(viewportWidth);
  const currentClamped = clampSidebarWidth(resize.width, viewportWidth);

  const gitTab = tab === 'tree' ? null : gitState[tab];
  const refresh = gitTab
    ? { run: gitTab.refresh, disabled: gitTab.loading || (tab === 'changes' && gitState.changes.busy) }
    : treeRefresh;
  const refreshLabel = tab === 'tree' ? t('목록과 상태 새로고침') : t('{name} 새로 고침', { name: tab === 'changes' ? t('변경 사항') : t('커밋 이력') });

  return <aside className="doc-sidebar project-sidebar-tabs" aria-label={t('프로젝트 {label} 탐색', { label })}>
    <div className="doc-sidebar-heading">
      <PanelTabs
        idPrefix={id}
        label={t('프로젝트 자료 보기')}
        tabs={tabs}
        shown={tab}
        iconOnly
        dots={{ changes: pendingCount > 0 }}
        onChoose={onTabChange}
      />
      {(actions || refresh) && <div className="doc-sidebar-actions" role="group" aria-label={t('자료 작업')}>
        {actions}
        {refresh && <button type="button" className="doc-sidebar-action" aria-label={refreshLabel} title={refreshLabel} disabled={refresh.disabled} onClick={() => { void refresh.run(); }}>
          <ChromeIcon name="refresh" size={17} />
        </button>}
      </div>}
      <DrawerClose onClose={onCloseDrawer} />
      <button type="button" className="doc-sidebar-toggle" aria-label={t('{label} 탐색 {action}', { label, action: expanded ? t('접기') : t('펼치기') })} title={expanded ? t('접기') : t('펼치기')} aria-expanded={expanded} onClick={onToggle}>
        <span className="doc-sidebar-toggle-label" aria-hidden="true">{expanded ? t('접기') : t('펼치기')}</span>
        <span aria-hidden="true">{expanded ? '‹' : '›'}</span>
      </button>
    </div>
    <div id={`${id}-tree`} role="tabpanel" aria-labelledby={`${id}-tab-tree`} className="doc-sidebar-content" hidden={tab !== 'tree'}>{children}</div>
    <div id={`${id}-changes`} role="tabpanel" aria-labelledby={`${id}-tab-changes`} className="doc-sidebar-content doc-sidebar-content-git" hidden={tab !== 'changes'}>
      {tab === 'changes' && (expanded || drawerOpen) && <SidebarChanges state={gitState.changes} onSelectUnit={onCloseDrawer} />}
    </div>
    <div id={`${id}-history`} role="tabpanel" aria-labelledby={`${id}-tab-history`} className="doc-sidebar-content doc-sidebar-content-git" hidden={tab !== 'history'}>
      {tab === 'history' && (expanded || drawerOpen) && <SidebarHistory state={gitState.history} onSelectCommit={onCloseDrawer} />}
    </div>
    {expanded && <div
      role="separator"
      aria-orientation="vertical"
      aria-label={t('왼쪽 탐색 영역 너비 조절')}
      aria-valuemin={MIN_SIDEBAR_WIDTH}
      aria-valuemax={maxWidth}
      aria-valuenow={currentClamped}
      tabIndex={0}
      title={t('드래그하여 너비 조절 · 더블클릭으로 기본값 복원')}
      className={`doc-sidebar-resizer${resize.resizing ? ' is-resizing' : ''}`}
      onPointerDown={startResize}
      onDoubleClick={resize.resetWidth}
      onKeyDown={onResizeKey}
    />}
  </aside>;
}
