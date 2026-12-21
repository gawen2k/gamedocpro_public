import { useEffect, useId, useRef, useState, type MouseEvent as ReactMouseEvent } from 'react';
import { apiMessage } from './apiError';
import { projectEntryRoute, type Project } from './project';
import { openProjectRestoreResult } from './projectBackup';
import { readProjectDirectory, useProjectOpen } from './projectDirectory';
import { openSystemSettings } from './settingsDialog';
import { ChromeIcon } from './WorkspaceChrome';
import { t } from './i18n';

const lastProjectRouteKey = 'gdp.last-project-route.v1';
const projectPath = /^\/p\/(proj_[A-Za-z0-9][A-Za-z0-9_-]*)(?:\/([^\s#?]*))?(?:\?[^\s#]*)?$/;
const editingSections = ['docs', 'sheets', 'assets', 'views'];

function parseProjectRoute(route: string | null): { id: string; editing: boolean } | null {
  const match = projectPath.exec(route ?? ''); if (!match) return null;
  return { id: match[1], editing: editingSections.includes((match[2] ?? '').split('/')[0]) };
}

export function rememberProjectRoute(route: string): void {
  if (!parseProjectRoute(route)) return;
  try { sessionStorage.setItem(lastProjectRouteKey, route); } catch { /* ignore storage errors */ }
  try { localStorage.setItem(lastProjectRouteKey, route); } catch { /* ignore storage errors */ }
}

/** The current project: the one this browser worked in last, and the editing screen to return to. */
export function readCurrentProject(): { id: string; route: string } | null {
  for (const store of [() => sessionStorage, () => localStorage]) {
    try {
      const route = store().getItem(lastProjectRouteKey); const value = parseProjectRoute(route);
      if (value) return { id: value.id, route: value.editing ? route! : projectEntryRoute(value) };
    } catch { /* ignore storage errors */ }
  }
  return null;
}

function plainClick(event: ReactMouseEvent<HTMLAnchorElement>): boolean {
  return event.button === 0 && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey;
}

/** The PROJECT pull-down: every project this browser can open, then a separated "new project" action. */
function ProjectMenu({ navigate, onClose }: { navigate: (path: string, replace?: boolean) => unknown; onClose: () => void }) {
  const [projects, setProjects] = useState<Project[] | null>(null);
  const [failed, setFailed] = useState('');
  const [revision, setRevision] = useState(0);
  const { busy, error, resume, open } = useProjectOpen(navigate);
  useEffect(() => {
    const controller = new AbortController(); setProjects(null); setFailed('');
    readProjectDirectory(controller.signal).then(value => { if (!controller.signal.aborted) setProjects(value); }).catch(problem => { if (!controller.signal.aborted) setFailed(apiMessage(problem)); });
    return () => controller.abort();
  }, [revision]);
  const here = parseProjectRoute(window.location.pathname + window.location.search);
  function choose(event: ReactMouseEvent<HTMLAnchorElement>, item: Project) {
    if (!plainClick(event)) return;
    event.preventDefault(); if (busy) return;
    if (here?.editing && here.id === item.id) { onClose(); return; }
    void open(item);
  }
  return <>
    {error && <div className="workspace-project-alert" role="alert"><p>{error}</p>{resume && <button type="button" onClick={() => { onClose(); openProjectRestoreResult(resume); }}>{t('복원 결과/작업 시작 계속')}</button>}</div>}
    {failed && <div className="workspace-project-alert" role="alert"><p>{failed}</p><button type="button" onClick={() => setRevision(value => value + 1)}>{t('목록 다시 불러오기')}</button></div>}
    {!!projects?.length && <ul className="workspace-project-list">{projects.map(item => {
      const current = here?.id === item.id;
      return <li key={item.id}><a href={projectEntryRoute(item)} aria-current={current ? 'true' : undefined} aria-disabled={busy ? true : undefined} title={item.name} onClick={event => choose(event, item)}>
        <ChromeIcon name="monitor" size={15} />
        <span className="workspace-project-name">{item.name}</span>
        {busy === item.id ? <small>{t('여는 중…')}</small> : item.availability === 'unavailable' && <small>{t('폴더 확인 필요')}</small>}
        {current && <ChromeIcon name="check" size={15} />}
      </a></li>;
    })}</ul>}
    {!failed && !projects && <p className="workspace-project-note" role="status">{t('프로젝트를 불러오는 중…')}</p>}
    {projects && !projects.length && <p className="workspace-project-note">{t('프로젝트가 없습니다.')}</p>}
    <div className="workspace-project-new"><a href="/projects/new" onClick={event => { if (!plainClick(event)) return; event.preventDefault(); if (navigate('/projects/new') !== false) onClose(); }}><ChromeIcon name="plus" size={15} />{t('새 프로젝트')}</a></div>
  </>;
}

/** Shared top-left controls of every app screen: 설정 (popup) and the PROJECT pull-down. */
export function WorkspaceModeSwitch({ navigate }: { navigate: (path: string, replace?: boolean) => unknown }) {
  const [open, setOpen] = useState(false);
  const id = useId();
  const wrap = useRef<HTMLElement>(null); const toggle = useRef<HTMLButtonElement>(null);
  const location = window.location.pathname + window.location.search;
  // Moving to another screen that keeps this bar mounted closes the menu.
  const opened = useRef(location);
  useEffect(() => { if (opened.current !== location) { opened.current = location; setOpen(false); } }, [location]);
  useEffect(() => {
    if (!open) return;
    const outside = (event: PointerEvent) => { if (event.target instanceof Node && !wrap.current?.contains(event.target)) setOpen(false); };
    // Escape closes only this menu; an edit or panel beneath it stays as it is.
    const key = (event: KeyboardEvent) => { if (event.key === 'Escape') { event.stopPropagation(); setOpen(false); toggle.current?.focus(); } };
    document.addEventListener('pointerdown', outside, true); document.addEventListener('keydown', key, true);
    return () => { document.removeEventListener('pointerdown', outside, true); document.removeEventListener('keydown', key, true); };
  }, [open]);
  return <nav ref={wrap} className="workspace-mode-switch" aria-label={t('화면 전환')}>
    <a href="/settings" className="workspace-switch-item workspace-switch-settings" onClick={event => { if (!plainClick(event)) return; event.preventDefault(); setOpen(false); openSystemSettings(); }}>
      <ChromeIcon name="gear" size={14} /><span>{t('설정')}</span>
    </a>
    {/* Opening keeps focus where it was: an editor may be composing. */}
    <button ref={toggle} type="button" className="workspace-switch-item click-outside-ignore" aria-haspopup="true" aria-expanded={open} aria-controls={id} onMouseDown={event => event.preventDefault()} onClick={() => setOpen(value => !value)}>
      PROJECT<ChromeIcon name="chev" size={14} />
    </button>
    {open && <div id={id} className="workspace-project-menu" role="group" aria-label={t('프로젝트 목록')}><ProjectMenu navigate={navigate} onClose={() => setOpen(false)} /></div>}
  </nav>;
}
