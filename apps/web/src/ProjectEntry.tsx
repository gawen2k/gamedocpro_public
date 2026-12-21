import { useEffect, useRef, useState } from 'react';
import { apiMessage } from './apiError';
import { openProjectRestoreResult } from './projectBackup';
import { readProjectDirectory, useProjectOpen } from './projectDirectory';
import { readCurrentProject, WorkspaceModeSwitch } from './WorkspaceModeSwitch';
import { ChromeIcon } from './WorkspaceChrome';
import './projects.css';
import { t } from './i18n';

/**
 * `/main` has no screen of its own: it continues the current project's editing screen, or the most
 * recently opened project. Without any project it only says that one has to be created first.
 */
export default function ProjectEntry({ navigate }: { navigate: (path: string, replace?: boolean) => unknown }) {
  const [state, setState] = useState<'loading' | 'opening' | 'empty' | 'failed'>('loading');
  const [message, setMessage] = useState('');
  const [revision, setRevision] = useState(0);
  const heading = useRef<HTMLHeadingElement>(null);
  const { busy, error, resume, open, cancel } = useProjectOpen(navigate);
  useEffect(() => {
    const controller = new AbortController(); setState('loading'); setMessage('');
    const current = readCurrentProject();
    readProjectDirectory(controller.signal).then(projects => {
      if (controller.signal.aborted) return;
      const known = current && projects.find(item => item.id === current.id);
      if (current && known?.availability === 'available') { navigate(current.route, true); return; }
      const next = known || projects.find(item => item.availability === 'available') || projects[0];
      if (next) { setState('opening'); void open(next, true); } else setState('empty');
    }).catch(problem => {
      if (controller.signal.aborted) return;
      // The list could not be read; the project in use still opens and reports its own problem.
      if (current) { navigate(current.route, true); return; }
      setMessage(apiMessage(problem)); setState('failed');
    });
    return () => { controller.abort(); cancel(); };
  }, [revision, navigate, open, cancel]);
  // The notice appears after a wait; focus moved meanwhile (설정, PROJECT) stays where the user put it.
  useEffect(() => { if (state === 'empty' && (!document.activeElement || document.activeElement === document.body)) heading.current?.focus(); }, [state]);
  const problem = error || (state === 'failed' ? message : '');
  return <div className="project-shell"><div className="project-main">
    <header className="project-topbar project-main-topbar"><WorkspaceModeSwitch navigate={navigate} /></header>
    <main className="project-content project-entry">
      {problem ? <div className="project-error" role="alert"><p>{problem}</p>{resume && <button type="button" onMouseDown={event => event.preventDefault()} onClick={() => openProjectRestoreResult(resume)}>{t('복원 결과/작업 시작 계속')}</button>}<button type="button" disabled={!!busy} onClick={() => setRevision(value => value + 1)}>{t('다시 시도')}</button></div>
        : state === 'empty' ? <section className="project-entry-empty" aria-labelledby="project-entry-heading">
          <ChromeIcon name="alert" size={28} />
          <h1 id="project-entry-heading" ref={heading} tabIndex={-1}>{t('프로젝트가 없습니다')}</h1>
          <p>{t('작업을 시작하려면 먼저 프로젝트를 만들어 주세요.')}</p>
          <button type="button" className="project-primary" onClick={() => navigate('/projects/new')}><ChromeIcon name="plus" />{t('새 프로젝트')}</button>
        </section>
        : <p role="status">{t('프로젝트를 여는 중…')}</p>}
    </main>
  </div></div>;
}
