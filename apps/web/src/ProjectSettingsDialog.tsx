import { useEffect, useState } from 'react';
import { ApiError, apiMessage, formatDate } from './apiError';
import BaseWorldSettings from './BaseWorldSettings';
import LocalPlanningTokens from './LocalPlanningTokens';
import Modal from './Modal';
import { changesUrl } from './gitChanges';
import { projectRequest, projectRoute, type Project } from './project';
import { relativeTime } from './projectDisplay';
import { ChromeIcon } from './WorkspaceChrome';
import './project-home.css';
import type { ProjectNameView } from '../../../packages/contracts/http-types';
import { t } from './i18n';

export function LocalContributorSettings({ projectId }: { projectId: string }) {
  const [name, setName] = useState(''); const [notice, setNotice] = useState(''); const [busy, setBusy] = useState(false);
  const path = `/projects/${encodeURIComponent(projectId)}/local-contributor`;
  useEffect(() => {
    const controller = new AbortController();
    projectRequest<{ name: string | null }>(path, { signal: controller.signal })
      .then(value => { if (!controller.signal.aborted) setName(value.name ?? ''); })
      .catch(error => { if (!controller.signal.aborted) setNotice(apiMessage(error)); });
    return () => controller.abort();
  }, [path]);
  async function save() {
    setBusy(true); setNotice('');
    try {
      const result = await projectRequest<{ name: string }>(path, { method: 'PUT', body: { name }, key: crypto.randomUUID() });
      setName(result.name); setNotice(t('수정자 이름을 저장했습니다. 이후 저장하는 변경부터 기록합니다.'));
    } catch (error) { setNotice(apiMessage(error)); }
    finally { setBusy(false); }
  }
  return <section className="project-home-card" aria-labelledby="local-contributor-heading">
    <h2 id="local-contributor-heading">{t('수정자 이름')}</h2>
    <p className="project-home-muted">{t('이 프로젝트에서 저장하는 변경에 기록할 이름입니다. 외부 AI는 연결자로 표시합니다. 설정 전의 수정자는 확인할 수 없습니다.')}</p>
    <form className="project-home-contributor-form" onSubmit={event => { event.preventDefault(); void save(); }}>
      <label htmlFor="local-contributor-name">{t('이름')}</label>{' '}
      <input id="local-contributor-name" value={name} maxLength={80} onChange={event => setName(event.target.value)} />{' '}
      <button className="project-home-step" type="submit" disabled={busy || !name.trim()}>{t('이름 저장')}</button>
    </form>
    {notice && <p role="status">{notice}</p>}
  </section>;
}

/** Rename (ADR 0123): saves project.yaml as an uncommitted change; the user commits it on the changes screen. */
export function ProjectRenameForm({ scope, navigate, onRenamed }: { scope: { projectId: string }; navigate: (path: string) => void; onRenamed: (name: string) => void }) {
  const path = `/projects/${encodeURIComponent(scope.projectId)}/name`;
  const [view, setView] = useState<ProjectNameView | null>(null);
  const [name, setName] = useState(''); const [notice, setNotice] = useState(''); const [saved, setSaved] = useState(false);
  const [busy, setBusy] = useState(false); const [reload, setReload] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    projectRequest<ProjectNameView>(path, { signal: controller.signal })
      .then(value => { if (!controller.signal.aborted) { setView(value); setName(value.name); } })
      .catch(error => { if (!controller.signal.aborted) setNotice(apiMessage(error)); });
    return () => controller.abort();
  }, [path, reload]);
  if (!view) return notice ? <p role="status">{notice}</p> : null;
  const trimmed = name.trim();
  async function save() {
    if (!view) return;
    setBusy(true); setNotice(''); setSaved(false);
    try {
      const result = await projectRequest<{ name: string }>(path, { method: 'PUT', key: crypto.randomUUID(),
        body: { request_id: `req_${crypto.randomUUID().replaceAll('-', '')}`, name: trimmed, expected_digest: view.digest } });
      setSaved(true); setNotice(t('이름을 ‘{name}’(으)로 저장했습니다. 변경 사항에서 project.yaml을 커밋하면 이력에 남습니다.', { name: result.name }));
      onRenamed(result.name); setReload(value => value + 1);
    } catch (error) {
      setNotice(apiMessage(error));
      if (error instanceof ApiError && error.status === 412) setReload(value => value + 1);
    } finally { setBusy(false); }
  }
  const changes = changesUrl(scope.projectId);
  return <form className="project-home-contributor-form project-rename-form" onSubmit={event => { event.preventDefault(); void save(); }}>
    <label htmlFor="project-rename-name">{t('새 이름')}</label>{' '}
    <input id="project-rename-name" value={name} maxLength={80} onChange={event => { setName(event.target.value); setSaved(false); }} />{' '}
    <button className="project-home-step" type="submit" disabled={busy || !trimmed || trimmed === view.name}>{t('이름 바꾸기')}</button>
    {notice && <p role="status">{notice}{saved && <> <a href={changes} onClick={event => { if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return; event.preventDefault(); navigate(changes); }}>{t('변경 사항 열기')}</a></>}</p>}
  </form>;
}

/** Project settings popup: project facts, the base world, the contributor name and MCP tokens. */
export default function ProjectSettingsDialog({ scope, projectName, navigate, onClose }: { scope: { projectId: string }; projectName?: string; navigate: (path: string) => void; onClose: () => void }) {
  const [project, setProject] = useState<Project | null>(null);
  const [error, setError] = useState('');
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    const controller = new AbortController(); setError('');
    projectRequest<Project>(`/projects/${encodeURIComponent(scope.projectId)}`, { signal: controller.signal })
      .then(value => { if (!controller.signal.aborted) setProject(value); })
      .catch(problem => { if (!controller.signal.aborted) setError(apiMessage(problem)); });
    return () => controller.abort();
  }, [scope.projectId, revision]);
  const name = project?.name ?? projectName ?? t('프로젝트');
  const home = project ? projectRoute(project) : `/p/${encodeURIComponent(scope.projectId)}`;
  return <Modal title={t('프로젝트 설정')} description={name} labelledBy="project-settings-heading" className="modal-narrow" onClose={onClose}>
    <div className="project-settings">
      <section className="project-settings-section" aria-labelledby="project-settings-info">
        <h2 id="project-settings-info"><ChromeIcon name="monitor" />{t('프로젝트 정보')}</h2>
        {error ? <p role="alert">{error} <button type="button" onClick={() => setRevision(value => value + 1)}>{t('다시 확인')}</button></p>
          : !project ? <p role="status">{t('프로젝트 정보를 불러오는 중…')}</p>
          : <>
            {project.description && <p>{project.description}</p>}
            <dl className="project-settings-facts">
              <div><dt>{t('이름')}</dt><dd>{project.name}</dd></div>
              <div><dt>{t('저장 위치')}</dt><dd>{t('내 컴퓨터')}</dd></div>
              <div><dt>{t('만든 날짜')}</dt><dd>{formatDate(project.created_at)}</dd></div>
              <div><dt>{t('최근 열기')}</dt><dd title={formatDate(project.last_opened_at)}>{relativeTime(project.last_opened_at)}</dd></div>
            </dl>
            <ProjectRenameForm key={scope.projectId} scope={scope} navigate={navigate} onRenamed={() => setRevision(value => value + 1)} />
          </>}
        <div className="project-settings-actions"><a href={home} onClick={event => { if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return; event.preventDefault(); navigate(home); }}>{t('프로젝트 홈 열기')}</a></div>
      </section>
      <section className="project-settings-section" aria-labelledby="project-settings-base-world">
        <h2 id="project-settings-base-world"><ChromeIcon name="link" />{t('기반 세계관')}</h2>
        <p>{t('같은 세계관을 쓰는 다른 프로젝트의 설정 모듈을 읽기 전용으로 함께 봅니다. 원본은 그 프로젝트에만 있습니다.')}</p>
        <BaseWorldSettings key={scope.projectId} scope={scope} navigate={navigate} />
      </section>
      <section className="project-settings-section"><LocalContributorSettings projectId={scope.projectId} /></section>
      <section className="project-settings-section" aria-labelledby="project-settings-ai">
        <h2 id="project-settings-ai"><ChromeIcon name="link" />{t('외부 AI 연결')}</h2>
        <p>{t('로컬 MCP 토큰을 발급해 ChatGPT·Claude·Gemini가 이 프로젝트의 문서를 읽고 직접 만들거나 고칠 수 있게 합니다. 바뀐 내용은 변경 사항에서 확인해 커밋합니다.')}</p>
        <LocalPlanningTokens key={scope.projectId} projectId={scope.projectId} />
      </section>
    </div>
  </Modal>;
}
