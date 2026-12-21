import { lazy, Suspense, useEffect, useRef, useState, type KeyboardEvent } from 'react';
import { apiMessage, formatDate } from './apiError';
import BaseWorldSettings from './BaseWorldSettings';
import LocalPlanningTokens from './LocalPlanningTokens';
import ProjectBackupTrigger from './ProjectBackupTrigger';
import { LocalContributorSettings, ProjectRenameForm } from './ProjectSettingsDialog';
import { projectRequest, projectRoute, type Project } from './project';
import { relativeTime } from './projectDisplay';
import { ChromeIcon } from './WorkspaceChrome';
import { t } from './i18n';
import './project-home.css';

const ProjectDiagnosticsPanel = lazy(() => import('./ProjectDiagnosticsPanel'));

export type ProjectSubTabId = 'info' | 'settings' | 'diagnostics';

type SubTabItem = { id: ProjectSubTabId; label: string };

export default function SettingsProjectPanel({
  scope,
  navigate,
  onClose,
}: {
  scope: { projectId: string };
  navigate: (path: string) => void;
  onClose?: () => void;
}) {
  const subTabs: SubTabItem[] = [
    { id: 'info', label: t('정보') },
    { id: 'settings', label: t('설정') },
    { id: 'diagnostics', label: t('진단') },
  ];
  const [subTab, setSubTab] = useState<ProjectSubTabId>('info');
  const [project, setProject] = useState<Project | null>(null);
  const [error, setError] = useState('');
  const [revision, setRevision] = useState(0);
  const tabRefs = useRef<Array<HTMLButtonElement | null>>([]);

  useEffect(() => {
    const controller = new AbortController();
    setError('');
    projectRequest<Project>(`/projects/${encodeURIComponent(scope.projectId)}`, {
      signal: controller.signal,
    })
      .then(value => { if (!controller.signal.aborted) setProject(value); })
      .catch(problem => { if (!controller.signal.aborted) setError(apiMessage(problem)); });
    return () => controller.abort();
  }, [scope.projectId, revision]);

  function handleKeyDown(event: KeyboardEvent<HTMLButtonElement>, index: number) {
    let next: number | null = null;
    if (event.key === 'ArrowRight') next = (index + 1) % subTabs.length;
    else if (event.key === 'ArrowLeft') next = (index - 1 + subTabs.length) % subTabs.length;
    else if (event.key === 'Home') next = 0;
    else if (event.key === 'End') next = subTabs.length - 1;
    if (next === null) return;
    event.preventDefault();
    setSubTab(subTabs[next].id);
    tabRefs.current[next]?.focus();
  }

  const home = projectRoute({ id: scope.projectId });

  return (
    <div className="settings-project-panel">
      <div className="settings-subtabs" role="tablist" aria-label={t('프로젝트 관리 항목')}>
        {subTabs.map((item, index) => {
          const selected = subTab === item.id;
          return (
            <button
              key={item.id}
              ref={node => { tabRefs.current[index] = node; }}
              id={`settings-project-tab-${item.id}`}
              type="button"
              role="tab"
              aria-selected={selected}
              aria-controls={`settings-project-panel-${item.id}`}
              tabIndex={selected ? 0 : -1}
              className={`settings-subtab${selected ? ' is-active' : ''}`}
              onClick={() => setSubTab(item.id)}
              onKeyDown={event => handleKeyDown(event, index)}
            >
              {item.label}
            </button>
          );
        })}
      </div>

      {subTab === 'info' && (
        <section
          id="settings-project-panel-info"
          role="tabpanel"
          aria-labelledby="settings-project-tab-info"
          className="project-settings"
        >
          <section className="project-settings-section" aria-labelledby="settings-project-info-heading">
            <h3 id="settings-project-info-heading"><ChromeIcon name="monitor" />{t('프로젝트 정보')}</h3>
            {error ? (
              <p role="alert">{error} <button type="button" onClick={() => setRevision(value => value + 1)}>{t('다시 확인')}</button></p>
            ) : !project ? (
              <p role="status">{t('프로젝트 정보를 불러오는 중…')}</p>
            ) : (
              <>
                {project.description && <p>{project.description}</p>}
                <dl className="project-settings-facts">
                  <div><dt>{t('이름')}</dt><dd>{project.name}</dd></div>
                  <div><dt>{t('저장 위치')}</dt><dd>{t('내 컴퓨터')}</dd></div>
                  <div><dt>{t('만든 날짜')}</dt><dd>{formatDate(project.created_at)}</dd></div>
                  <div><dt>{t('최근 열기')}</dt><dd title={formatDate(project.last_opened_at)}>{relativeTime(project.last_opened_at)}</dd></div>
                </dl>
                <ProjectRenameForm
                  key={scope.projectId}
                  scope={scope}
                  navigate={navigate}
                  onRenamed={() => setRevision(value => value + 1)}
                />
              </>
            )}
            <div
              className="project-settings-actions"
              onClick={event => { if (event.target instanceof Element && event.target.closest('button')) onClose?.(); }}
            >
              <a
                href={home}
                onClick={event => {
                  if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
                  event.preventDefault();
                  navigate(home);
                }}
              >
                {t('프로젝트 홈 열기')}
              </a>
              <ProjectBackupTrigger scope={scope} projectName={project?.name} />
            </div>
          </section>
        </section>
      )}

      {subTab === 'settings' && (
        <section
          id="settings-project-panel-settings"
          role="tabpanel"
          aria-labelledby="settings-project-tab-settings"
          className="project-settings"
        >
          <section className="project-settings-section" aria-labelledby="settings-project-base-world">
            <h3 id="settings-project-base-world"><ChromeIcon name="link" />{t('기반 세계관')}</h3>
            <p>{t('같은 세계관을 쓰는 다른 프로젝트의 설정 모듈을 읽기 전용으로 함께 봅니다. 원본은 그 프로젝트에만 있습니다.')}</p>
            <BaseWorldSettings key={scope.projectId} scope={scope} navigate={navigate} />
          </section>
          <section className="project-settings-section"><LocalContributorSettings projectId={scope.projectId} /></section>
          <section className="project-settings-section" aria-labelledby="settings-project-local-ai">
            <h3 id="settings-project-local-ai"><ChromeIcon name="link" />{t('외부 AI 연결')}</h3>
            <p>{t('로컬 MCP 토큰을 발급해 ChatGPT·Claude·Gemini가 이 프로젝트의 문서를 읽고 직접 만들거나 고칠 수 있게 합니다. 바뀐 내용은 변경 사항에서 확인해 커밋합니다.')}</p>
            <LocalPlanningTokens key={scope.projectId} projectId={scope.projectId} />
          </section>
        </section>
      )}

      {subTab === 'diagnostics' && (
        <section
          id="settings-project-panel-diagnostics"
          role="tabpanel"
          aria-labelledby="settings-project-tab-diagnostics"
        >
          <Suspense fallback={<p role="status">{t('프로젝트 진단을 불러오는 중…')}</p>}>
            <ProjectDiagnosticsPanel
              key={scope.projectId}
              scope={scope}
              projectName={project?.name}
              onClose={onClose ?? (() => {})}
              embedded
            />
          </Suspense>
        </section>
      )}
    </div>
  );
}
