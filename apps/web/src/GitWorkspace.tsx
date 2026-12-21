import { useEffect, useState, type MouseEvent } from 'react';
import { apiMessage } from './apiError';
import { projectRequest, projectRoute, type Project } from './project';
import {
  changeLabels, changesUrl, formatBytes, historyUrl, readCommit, readCommitDiff, readWorkingDiff,
  type GitCommitDetail, type GitFileDiff, type GitRoute, type GitScope,
} from './gitChanges';
import { displayedFiles } from './changedTree';
import ProjectSidebar from './ProjectSidebar';
import ResourceRestoreDialog, { type RestoreItem } from './ResourceRestoreDialog';
import { sectionLinks } from './projectTree';
import { useSidebarWidth } from './sidebarWidth';
import { useWorkspaceGit, type WorkspaceChangesState, type WorkspaceGitState, type WorkspaceHistoryState } from './useWorkspaceGit';
import { ChromeIcon, DrawerBackdrop, DrawerToggle, useWorkspaceDrawer, WorkspaceNotice } from './WorkspaceChrome';
import { WorkspaceModeSwitch } from './WorkspaceModeSwitch';
import { t } from './i18n';
import './document-workspace.css';
import './document-panels.css';
import './git-changes.css';

type Loaded<T> = { state: 'idle' } | { state: 'loading' } | { state: 'ready'; value: T } | { state: 'error'; message: string };

/** One file's line diff: added and removed lines with numbers; unchanged stretches between hunks stay collapsed. */
export function DiffView({ diff }: { diff: GitFileDiff }) {
  if (diff.binary) return <p className="git-diff-note">{t('미디어·이진 파일은 줄 단위로 비교하지 않습니다. 크기 {old} → {new}', { old: formatBytes(diff.old_size), new: formatBytes(diff.new_size) })}</p>;
  if (diff.too_large) return <p className="git-diff-note">{t('파일이 커서 줄 비교를 생략했습니다. 크기 {old} → {new}', { old: formatBytes(diff.old_size), new: formatBytes(diff.new_size) })}</p>;
  if (!diff.hunks.length) return <p className="git-diff-note">{diff.renamed_from ? t('내용은 그대로이고 파일 이름이나 위치만 바뀌었습니다.') : t('내용 차이가 없습니다.')}</p>;
  return <div className="git-diff" role="table" aria-label={t('{path} 줄 단위 변경', { path: diff.path })}>
    {diff.hunks.map((hunk, index) => <div key={`${hunk.old_start}:${hunk.new_start}`} role="rowgroup" className="git-diff-hunk">
      {(index > 0 || hunk.old_start > 1 || hunk.new_start > 1) && <div role="row" className="git-diff-gap"><span role="cell">{t('⋯ 바뀌지 않은 줄 생략 · {line}번째 줄부터', { line: hunk.new_start || hunk.old_start })}</span></div>}
      {hunk.lines.map((line, position) => <div role="row" key={position} className={`git-diff-line is-${line.kind}`}>
        <span role="cell" className="git-diff-number" aria-label={t('이전 줄')}>{line.old_line ?? ''}</span>
        <span role="cell" className="git-diff-number" aria-label={t('새 줄')}>{line.new_line ?? ''}</span>
        <span role="cell" className="git-diff-sign" aria-label={line.kind === 'add' ? t('추가') : line.kind === 'remove' ? t('삭제') : t('유지')}>{line.kind === 'add' ? '+' : line.kind === 'remove' ? '−' : ' '}</span>
        <span role="cell" className="git-diff-text">{line.kind === 'remove' ? <del>{line.text || ' '}</del> : line.kind === 'add' ? <ins>{line.text || ' '}</ins> : line.text || ' '}</span>
      </div>)}
    </div>)}
    {diff.truncated && <p className="git-diff-note">{t('표시 한도에서 줄 목록을 잘랐습니다.')}</p>}
  </div>;
}

function DiffPanel({ value, path }: { value: Loaded<GitFileDiff>; path: string | null }) {
  if (!path) return <p className="git-muted">{t('파일을 고르면 바뀐 줄을 보여 줍니다.')}</p>;
  if (value.state === 'loading' || value.state === 'idle') return <p className="git-muted" role="status">{t('변경 내용을 불러오는 중…')}</p>;
  if (value.state === 'error') return <p className="doc-warning" role="alert">{t('변경 내용을 확인하지 못했습니다 · {message}', { message: value.message })}</p>;
  return <DiffView diff={value.value} />;
}

function WorkingFileDiff({ scope, path, renamedFrom, change, showBadge, sameAsHead, generation, head }: {
  scope: GitScope;
  path: string;
  renamedFrom: string | null;
  change: 'added' | 'modified' | 'deleted';
  showBadge: boolean;
  sameAsHead: boolean;
  generation: number | undefined;
  head: string | undefined;
}) {
  const [diff, setDiff] = useState<Loaded<GitFileDiff>>({ state: 'loading' });
  useEffect(() => {
    const controller = new AbortController();
    setDiff({ state: 'loading' });
    readWorkingDiff(scope, path, controller.signal)
      .then(value => { if (!controller.signal.aborted) setDiff({ state: 'ready', value }); })
      .catch(problem => { if (!controller.signal.aborted) setDiff({ state: 'error', message: apiMessage(problem) }); });
    return () => controller.abort();
  }, [scope.projectId, path, generation, head]);
  return <div className="git-diff-column" aria-label={t('선택한 파일의 변경 내용')}>
    <h2 className="git-diff-title">
      {renamedFrom ? <span className="git-badge is-modified">{t('이름 변경')}</span> : showBadge && <span className={`git-badge is-${change}`}>{changeLabels[change]}</span>}
      <span>{renamedFrom && <><span className="git-renamed-from">{renamedFrom}</span> → </>}{path}</span>
      {sameAsHead && <span className="git-badge is-same" title={t('저장된 내용이 마지막 커밋과 같습니다. 커밋하면 새 기록 없이 목록에서 정리됩니다.')}>{t('HEAD와 같음')}</span>}
    </h2>
    <DiffPanel value={diff} path={path} />
  </div>;
}

function InlineChangesDiffView({ scope, state }: { scope: GitScope; state: WorkspaceChangesState }) {
  const { changes, units, activeUnit, loading, error, blocked, busy, notice, noticeId, dismissNotice, notify, refresh } = state;
  const [restoring, setRestoring] = useState<RestoreItem[] | null>(null);
  // A document or asset deleted before a commit can come back with HEAD's content (ADR 0120 되살리기).
  const restorable: RestoreItem[] = activeUnit
    ? activeUnit.files.flatMap(file => file.restorable ? [{ kind: file.restorable.kind, id: file.restorable.id, title: file.restorable.title }] : [])
    : [];
  return <section className="git-panel" aria-labelledby="git-changes-heading">
    <div className="git-panel-head">
      <div>
        <h1 id="git-changes-heading">
          {activeUnit ? <>
            <span>{activeUnit.title}</span>
            <span className={`git-badge is-${activeUnit.change}`}>{activeUnit.renamed ? t('이름 변경') : changeLabels[activeUnit.change]}</span>
          </> : <>{t('변경 사항')}{changes && <small>{t('{count}개', { count: units.length })}</small>}</>}
        </h1>
      </div>
      {restorable.length > 0 && <button type="button" className="git-restore-trigger" disabled={busy || blocked || loading} onClick={() => setRestoring(restorable)}>{t('되살리기')}</button>}
    </div>
    {restoring && <ResourceRestoreDialog route={scope} items={restoring} onClose={() => setRestoring(null)} onRestored={result => {
      setRestoring(null);
      const count = result.restored_document_ids.length + result.restored_asset_ids.length;
      notify(t('{count}개 자료를 마지막 커밋 내용으로 되살렸습니다. 커밋하면 새 기록 없이 목록에서 정리됩니다.', { count }));
      void refresh();
    }} />}
    <WorkspaceNotice message={notice} noticeId={noticeId} onDismiss={dismissNotice} />
    {error && <p className="doc-error" role="alert">{error}</p>}
    {blocked && <p className="doc-warning" role="alert">{t('원본이나 Git에 외부 변경이 있어 지금은 커밋할 수 없습니다. ⋯ 메뉴의 프로젝트 진단에서 확인해 주세요. 저장된 원본은 그대로 보존됩니다.')}</p>}
    {loading && !changes ? <p className="git-muted" role="status">{t('변경 사항을 불러오는 중…')}</p>
      : changes && !units.length ? <div className="git-empty"><ChromeIcon name="check" size={22} /><p>{t('커밋 전 변경이 없습니다. 저장한 내용이 모두 Git 이력에 있습니다.')}</p></div>
      : activeUnit ? <div className="git-diff-stack">
        {displayedFiles(activeUnit.files).map(file => <WorkingFileDiff
          key={file.path}
          scope={scope}
          path={file.path}
          renamedFrom={file.renamed_from}
          change={file.change}
          showBadge={displayedFiles(activeUnit.files).length > 1}
          sameAsHead={file.same_as_head}
          generation={changes?.generation}
          head={changes?.head}
        />)}
      </div>
      : <p className="git-muted">{t('왼쪽에서 문서를 고르면 바뀐 내용을 보여 줍니다.')}</p>}
  </section>;
}

function InlineHistoryDetailView({ scope, state }: { scope: GitScope; state: WorkspaceHistoryState }) {
  const { commits, loading, error, selectedCommit } = state;
  const [detail, setDetail] = useState<Loaded<GitCommitDetail>>({ state: 'idle' });
  const [path, setPath] = useState<string | null>(null);
  const [diff, setDiff] = useState<Loaded<GitFileDiff>>({ state: 'idle' });

  useEffect(() => {
    if (!selectedCommit) { setDetail({ state: 'idle' }); setPath(null); setDiff({ state: 'idle' }); return; }
    const controller = new AbortController();
    setDetail({ state: 'loading' });
    setPath(null);
    setDiff({ state: 'idle' });
    readCommit(scope, selectedCommit.oid, controller.signal)
      .then(value => { if (!controller.signal.aborted) { setDetail({ state: 'ready', value }); setPath(value.files[0]?.path ?? null); } })
      .catch(problem => { if (!controller.signal.aborted) setDetail({ state: 'error', message: apiMessage(problem) }); });
    return () => controller.abort();
  }, [scope.projectId, selectedCommit?.oid]);

  useEffect(() => {
    if (!selectedCommit || !path) { setDiff({ state: 'idle' }); return; }
    const controller = new AbortController();
    setDiff({ state: 'loading' });
    readCommitDiff(scope, selectedCommit.oid, path, controller.signal)
      .then(value => { if (!controller.signal.aborted) setDiff({ state: 'ready', value }); })
      .catch(problem => { if (!controller.signal.aborted) setDiff({ state: 'error', message: apiMessage(problem) }); });
    return () => controller.abort();
  }, [scope.projectId, selectedCommit?.oid, path]);

  return <section className="git-history-panel" aria-label={t('커밋 변경 내용')}>
    {error && <p className="doc-error" role="alert">{error}</p>}
    {!commits.length && loading ? <p className="git-muted" role="status">{t('커밋 이력을 불러오는 중…')}</p>
      : !commits.length && !error ? <p className="git-muted">{t('아직 커밋이 없습니다.')}</p>
      : !selectedCommit ? <p className="git-muted">{t('왼쪽에서 커밋을 고르면 바뀐 내용을 보여 줍니다.')}</p>
      : <div className="git-commit-detail">
        {detail.state === 'loading' && <p className="git-muted" role="status">{t('바뀐 파일을 불러오는 중…')}</p>}
        {detail.state === 'error' && <p className="doc-warning" role="alert">{t('커밋을 확인하지 못했습니다 · {message}', { message: detail.message })}</p>}
        {detail.state === 'ready' && (detail.value.files.length ? <div className="git-split">
          <ul className="git-file-list" aria-label={t('이 커밋에서 바뀐 파일')} tabIndex={0}>
            {detail.value.files.map(file => <li key={file.path} className={file.path === path ? 'is-active' : ''}>
              <button type="button" className="git-file" aria-current={file.path === path ? 'true' : undefined} onClick={() => setPath(file.path)}>
                <span className={`git-badge is-${file.change}`}>{changeLabels[file.change]}</span>
                <span className="git-file-text"><strong>{file.path}</strong></span>
              </button>
            </li>)}
            {detail.value.truncated && <li className="git-muted">{t('파일이 많아 일부만 표시합니다.')}</li>}
          </ul>
          <div key={path} className="git-diff-column" role="region" aria-label={t('선택한 파일의 변경 내용')} tabIndex={0}>
            <DiffPanel value={diff} path={path} />
          </div>
        </div> : <p className="git-muted">{t('이 커밋에서 바뀐 파일이 없습니다.')}</p>)}
      </div>}
  </section>;
}

/**
 * In-place 변경 사항 diff or 커밋 이력 detail shown inside a workspace's main area when the
 * left sidebar's 변경 사항 or 커밋 이력 icon tab is active (the editors stay mounted, hidden).
 */
export function InlineGitView({ scope, tab, gitState }: { scope: GitScope; tab: 'changes' | 'history'; gitState: WorkspaceGitState }) {
  return <div className={`git-inline git-inline-${tab}`}>
    {tab === 'changes'
      ? <InlineChangesDiffView scope={scope} state={gitState.changes} />
      : <InlineHistoryDetailView key={gitState.history.selectedOid} scope={scope} state={gitState.history} />}
  </div>;
}

/** The project's 변경 사항 (uncommitted saves → selected-file commit) and 커밋 이력 screens (ADR 0111). */
export default function GitWorkspace({ route, navigate }: { route: GitRoute; navigate: (path: string) => void }) {
  const [project, setProject] = useState<Project | null>(null);
  const scope = { projectId: route.projectId };
  useEffect(() => {
    const controller = new AbortController();
    projectRequest<Project>(`/projects/${encodeURIComponent(route.projectId)}`, { signal: controller.signal })
      .then(value => { if (!controller.signal.aborted) setProject(value); }).catch(() => { /* The panels report their own read errors. */ });
    return () => controller.abort();
  }, [route.projectId]);
  const go = (event: MouseEvent<HTMLAnchorElement>, url: string) => { if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return; event.preventDefault(); navigate(url); };
  const home = project ? projectRoute(project) : `/p/${encodeURIComponent(route.projectId)}`;
  const [expanded, setExpanded] = useState(true);
  const drawer = useWorkspaceDrawer(route.projectId);
  const resize = useSidebarWidth();
  const gitState = useWorkspaceGit(scope, null, route.view);
  const links = { tree: sectionLinks(scope)[0].href, changes: changesUrl(route.projectId), history: historyUrl(route.projectId) };
  return <div className={`doc-workspace doc-v2${expanded ? '' : ' doc-sidebar-closed'}${drawer.open ? ' doc-drawer-open' : ''}${resize.resizing ? ' doc-sidebar-resizing' : ''}`}>
    <header className="doc-topbar">
      <DrawerToggle open={drawer.open} onToggle={drawer.toggle} />
      <WorkspaceModeSwitch navigate={navigate} />
      <div className="doc-project-heading"><strong>{project?.name ?? t('프로젝트')}</strong></div>
      <a className="doc-project-link git-home-link" href={home} onClick={event => go(event, home)}>{t('프로젝트 정보')}</a>
    </header>
    <DrawerBackdrop open={drawer.open} onClose={drawer.close} />
    <div className="doc-layout" style={resize.layoutStyle}>
      <ProjectSidebar label={t('자료')} pendingCount={gitState.changes.changes?.status.pending_count ?? 0} expanded={expanded} drawerOpen={drawer.open}
        onToggle={() => setExpanded(value => !value)} onCloseDrawer={drawer.close}
        tab={route.view} onTabChange={tab => { if (tab !== route.view) navigate(links[tab]); }} gitState={gitState} resize={resize} />
      <main className="doc-main doc-main-git" aria-label={route.view === 'changes' ? t('변경 사항') : t('커밋 이력')}>
        <InlineGitView scope={scope} tab={route.view} gitState={gitState} />
      </main>
    </div>
  </div>;
}
