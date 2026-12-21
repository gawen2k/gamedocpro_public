import LanguageSwitch from './LanguageSwitch';
import './language-switch.css';
import { useEffect, useRef, useState, type FormEvent, type ReactNode } from 'react';
import { apiMessage } from './apiError';
import { clearDraft, newDraft, projectRequest, projectEntryRoute, projectWrittenEvent, type ProjectWritten, readDraft, saveDraft, suggestedFolder, type Directories, type Draft, type Project, type ProjectConfig } from './project';
import { openProjectRestore } from './projectBackup';
import './projects.css';
import { usePageRefreshGuard } from './usePageRefreshGuard';
import { ProjectHomeBar, ProjectHomeContent, useProjectHome } from './ProjectHome';
import { WorkspaceModeSwitch } from './WorkspaceModeSwitch';
import { t } from './i18n';

type Navigate = (path: string) => void;
type IconName = 'plus' | 'folder' | 'arrow' | 'monitor' | 'check' | 'back';
function Icon({ name, size = 20 }: { name: IconName; size?: number }) {
  const paths: Record<IconName, ReactNode> = {
    plus: <path d="M12 5v14M5 12h14" />,
    folder: <path d="M3 7V5a1 1 0 0 1 1-1h5l2 3h9a1 1 0 0 1 1 1v11H3V7Zm0 2h18" />,
    arrow: <path d="M5 12h14m-5-5 5 5-5 5" />,
    back: <path d="M19 12H5m5-5-5 5 5 5" />,
    monitor: <><rect x="3" y="3" width="18" height="13" rx="2" /><path d="M12 16v5m-5 0h10" /></>,
    check: <path d="m5 12 4 4L19 6" />,
  };
  return <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">{paths[name]}</svg>;
}
function Link({ to, navigate, children, className }: { to: string; navigate: Navigate; children: ReactNode; className?: string }) {
  return <a href={to} className={className} aria-current={className === 'project-nav-active' ? 'page' : undefined} onClick={event => { if (!event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey) { event.preventDefault(); navigate(to); } }}>{children}</a>;
}

function DirectoryPicker({ initial, onSelect, onClose }: { initial: string; onSelect: (path: string) => void; onClose: () => void }) {
  const [path, setPath] = useState(initial);
  const [listing, setListing] = useState<Directories | null>(null);
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(true);
  useEffect(() => {
    const controller = new AbortController(); setLoading(true); setError('');
    void projectRequest<Directories>(`/local/directories?path=${encodeURIComponent(path)}`, { signal: controller.signal })
      .then(data => { if (!controller.signal.aborted) setListing(data); })
      .catch(problem => { if (!controller.signal.aborted) setError(apiMessage(problem)); })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [path]);
  return <section className="folder-picker" aria-label={t('폴더 탐색')}>
    <div className="folder-picker-title"><strong>{t('저장할 폴더 선택')}</strong><button type="button" onClick={onClose}>{t('닫기')}</button></div>
    <p className="folder-current">{path}</p>
    {error && <p className="project-error" role="alert">{error}</p>}
    {loading ? <p role="status">{t('폴더를 불러오는 중…')}</p> : !error && listing && <>
      <div className="folder-options">{listing.parent && <button type="button" onClick={() => setPath(listing.parent!)}><Icon name="back" />{t('상위 폴더')}</button>}{listing.items.map(item => <button type="button" key={item.path} onClick={() => setPath(item.path)}><Icon name="folder" />{item.name}<Icon name="arrow" size={15} /></button>)}{listing.items.length === 0 && <p>{t('하위 폴더가 없습니다.')}</p>}</div>
      {listing.has_more && <p>{t('처음 500개 폴더를 표시합니다. 원하는 경로를 직접 입력할 수도 있습니다.')}</p>}
      <button type="button" className="project-primary" onClick={() => onSelect(listing.path)}>{t('이 폴더 선택')}<Icon name="check" size={17} /></button>
    </>}
  </section>;
}

/** The project creation form (`/projects/new`) and one project's information page (`/p/{id}`). */
export default function ProjectApp({ path, navigate }: { path: string; navigate: Navigate }) {
  const [config, setConfig] = useState<ProjectConfig | null>(null);
  const [project, setProject] = useState<Project | null>(null);
  const [draft, setDraft] = useState<Draft>(readDraft);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [writeFailed, setWriteFailed] = useState(false);
  const [error, setError] = useState('');
  const [revision, setRevision] = useState(0);
  const [picker, setPicker] = useState(false);
  const [draftWarning, setDraftWarning] = useState(false);
  const heading = useRef<HTMLHeadingElement>(null);
  const creating = path === '/projects/new';
  const detail = path.startsWith('/p/');
  usePageRefreshGuard(busy || writeFailed || picker || draftWarning || (creating && (!!draft.name || !!draft.description || !!draft.folder)));
  useEffect(() => { heading.current?.focus(); setError(''); setPicker(false); }, [path]);
  // A rename saved from the project settings (ADR 0123) shows on the open project home at once.
  const openedId = project?.id;
  useEffect(() => {
    if (!openedId) return;
    const controller = new AbortController();
    const renamed = (event: Event) => {
      const detail = (event as CustomEvent<ProjectWritten>).detail;
      if (!detail || detail.projectId !== openedId || detail.path !== '/name') return;
      projectRequest<Project>(`/projects/${encodeURIComponent(openedId)}`, { signal: controller.signal })
        .then(value => { if (!controller.signal.aborted) setProject(current => current?.id === value.id ? value : current); })
        .catch(() => { /* The next open shows the saved name. */ });
    };
    window.addEventListener(projectWrittenEvent, renamed);
    return () => { controller.abort(); window.removeEventListener(projectWrittenEvent, renamed); };
  }, [openedId]);
  useEffect(() => { if (creating) setDraftWarning(!saveDraft(draft)); }, [creating, draft]);
  useEffect(() => {
    const controller = new AbortController(); setLoading(true); setProject(null);
    async function load() {
      if (creating) {
        const settings = await projectRequest<ProjectConfig>('/config', { signal: controller.signal });
        if (controller.signal.aborted) return;
        setConfig(settings);
        setDraft(current => ({ ...current, parent: current.parent || settings.default_parent }));
      } else {
        const opened = await projectRequest<Project>(`/projects/${encodeURIComponent(path.slice(3))}`, { signal: controller.signal });
        if (!controller.signal.aborted) setProject(opened);
      }
    }
    void load().catch(problem => { if (!controller.signal.aborted) setError(apiMessage(problem)); })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [path, revision, creating]);

  function update(change: Partial<Draft>) { setDraft(current => ({ ...current, ...change, key: crypto.randomUUID() })); setError(''); }
  async function create(event: FormEvent) {
    event.preventDefault(); if (busy) return; setBusy(true); setError('');
    try {
      const created = await projectRequest<Project>('/projects', {
        key: draft.key,
        body: { name: draft.name.trim(), description: draft.description, parent_path: draft.parent.trim(), folder_name: draft.folder.trim() },
      });
      setWriteFailed(false); clearDraft(); setDraft(newDraft()); navigate(projectEntryRoute(created));
    } catch (problem) { setWriteFailed(true); setError(apiMessage(problem)); }
    finally { setBusy(false); }
  }
  const home = useProjectHome(detail ? project : null);
  return <div className="project-shell">
    <div className="project-main">
      {detail && project ? (
        <ProjectHomeBar project={project} data={home} navigate={navigate} />
      ) : (
        <header className="project-topbar">
          <div className="project-topbar-left">
            <WorkspaceModeSwitch navigate={navigate} />
            {creating && <span className="project-breadcrumb"><strong>{t('새 프로젝트 만들기')}</strong></span>}
          </div>
          <div className="project-top-actions">
            {creating && <button type="button" className="project-backup-trigger click-outside-ignore" onMouseDown={event => event.preventDefault()} onClick={openProjectRestore}>{t('백업에서 복원')}</button>}
            <LanguageSwitch />
          </div>
        </header>
      )}
      <main className={`project-content${creating ? ' project-content-narrow' : ' project-home-content'}`}>
        {error && <div className="project-error" role="alert"><p>{error}</p>{!busy && <button onClick={() => { setError(''); setRevision(value => value + 1); }}>{t('연결 다시 확인')}</button>}</div>}
        {creating ? <>
          <Link to="/main" navigate={navigate} className="project-back"><Icon name="back" size={16} />{t('돌아가기')}</Link>
          <div className="setup-heading"><p className="project-eyebrow">A NEW BEGINNING</p><h1 ref={heading} tabIndex={-1}>{t('새로운 기획을 시작해 볼까요?')}</h1><p>{t('프로젝트를 만들고, 흩어져 있던 아이디어를 한곳에 모으세요.')}</p></div>
          {draftWarning && <p className="project-warning">{t('이 브라우저는 임시 입력 저장을 허용하지 않습니다. 이 화면을 벗어나면 입력한 내용이 사라집니다.')}</p>}
          {loading || !config ? <p role="status">{t('작업 환경을 확인하는 중…')}</p> : <form className="setup-panel" onSubmit={create} onKeyDown={event => { if (event.key === 'Enter' && event.nativeEvent.isComposing) event.preventDefault(); }}>
            <div className="setup-panel-heading"><div><h2>{t('프로젝트에 이름을 붙여 주세요')}</h2><p className="setup-description">{t('빈 프로젝트로 시작합니다. 기획은 천천히 채워 나가세요.')}</p></div></div>
            <fieldset disabled={busy}><label className="project-field">{t('프로젝트 이름')} <span className="field-required">{t('필수')}</span><input autoFocus required maxLength={80} value={draft.name} placeholder={t('예: 나의 첫 번째 RPG')} onChange={event => update({ name: event.target.value, ...(draft.folder === suggestedFolder(draft.name) ? { folder: suggestedFolder(event.target.value) } : {}) })} /></label>
              <label className="project-field">{t('프로젝트 설명')} <span className="field-optional">{t('선택', undefined, 'optional')}</span><textarea maxLength={2000} value={draft.description} placeholder={t('어떤 게임을 만들고 싶나요? 간단한 메모도 좋아요.')} onChange={event => update({ description: event.target.value })} /><span className="field-counter">{draft.description.length} / 2,000</span></label>
              <div className="setup-path-section"><h3>{t('저장 위치')}</h3><label className="project-field">{t('상위 폴더 경로')}<div className="path-input"><input required maxLength={4096} value={draft.parent} onChange={event => update({ parent: event.target.value })} /><button type="button" onClick={() => setPicker(value => !value)}><Icon name="folder" size={17} />{t('폴더 선택')}</button></div></label>
                {picker && <DirectoryPicker initial={draft.parent || config.default_parent || ''} onClose={() => setPicker(false)} onSelect={value => { update({ parent: value }); setPicker(false); }} />}
                <label className="project-field">{t('새 폴더 이름')}<input required maxLength={100} value={draft.folder} placeholder="my-game-project" onChange={event => update({ folder: event.target.value })} /></label><p className="path-preview"><Icon name="folder" size={15} /><span>{draft.parent.replace(/[/\\]$/, '')}{draft.parent.includes('\\') ? '\\' : '/'}<strong>{draft.folder || t('새 폴더')}</strong></span></p><p className="field-help">{t('선택한 위치에 새 폴더를 만듭니다. 기존 파일이 있는 폴더에는 생성하지 않습니다.')}</p>
              </div>
              <div className="setup-footer"><Link to="/main" navigate={navigate} className="project-plain"><Icon name="back" size={17} />{t('돌아가기')}</Link><button type="submit" className="project-primary" disabled={busy}>{busy ? t('프로젝트를 만드는 중…') : t('프로젝트 만들기')}<Icon name="plus" size={17} /></button></div>
            </fieldset>
          </form>}
          <p className="setup-bottom-note"><Icon name="check" size={15} />{t('내 기획은 내 자료로. 문서와 변경 이력을 프로젝트에 함께 보관합니다.')}</p>
        </> : <>
          {loading ? <p role="status">{t('프로젝트를 여는 중…')}</p> : project && <ProjectHomeContent project={project} data={home} navigate={navigate} headingRef={heading} />}
        </>}
      </main>
    </div>
  </div>;
}
