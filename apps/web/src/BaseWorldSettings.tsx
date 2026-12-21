import { useEffect, useState } from 'react';
import { ApiError, apiMessage } from './apiError';
import { readBaseWorld, saveBaseWorld, type BaseWorldLink, type BaseWorldView } from './baseWorld';
import ChoiceMenu from './ChoiceMenu';
import { t } from './i18n';
import { changesUrl } from './gitChanges';
import { projectRequest, type Project } from './project';
import { readProjectStructure, type StructureScope } from './projectStructure';

const maxModules = 10;

/** Chooses the project and modules this project builds on (ADR 0127); saved in project.yaml, committed by the user. */
export default function BaseWorldSettings({ scope, navigate }: { scope: StructureScope; navigate: (path: string) => void }) {
  const [view, setView] = useState<BaseWorldView | null>(null);
  const [projects, setProjects] = useState<Project[]>([]);
  const [projectId, setProjectId] = useState('');
  const [modules, setModules] = useState<string[]>([]);
  const [available, setAvailable] = useState<string[] | null>(null);
  const [notice, setNotice] = useState(''); const [saved, setSaved] = useState(false);
  const [busy, setBusy] = useState(false); const [reload, setReload] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    const failed = (problem: unknown) => { if (!controller.signal.aborted) setNotice(apiMessage(problem)); };
    readBaseWorld(scope, controller.signal).then(async value => {
      if (controller.signal.aborted || !value) return;
      setView(value); setProjectId(value.link?.project_id ?? ''); setModules(value.link?.modules ?? []);
      const listed = await projectRequest<{ items: Project[] }>('/projects', { signal: controller.signal });
      if (!controller.signal.aborted) setProjects(listed.items.filter(item => item.id !== scope.projectId && item.availability === 'available'));
    }).catch(failed);
    return () => controller.abort();
  }, [scope.projectId, reload]);

  const reachable = projects.some(item => item.id === projectId);
  useEffect(() => {
    setAvailable(null);
    if (!reachable) return;
    const controller = new AbortController();
    readProjectStructure({ projectId }, controller.signal)
      .then(value => { if (!controller.signal.aborted) setAvailable(value.modules.map(item => item.module).filter(Boolean)); })
      .catch(problem => { if (!controller.signal.aborted) setNotice(apiMessage(problem)); });
    return () => controller.abort();
  }, [projectId, reachable]);

  if (!view) return notice ? <p role="status">{notice}</p> : <p role="status">{t('기반 세계관을 불러오는 중…')}</p>;
  const link = view.link;
  const summary = !link ? t('연결된 프로젝트가 없습니다.')
    : view.state === 'available' ? t('‘{name}’의 {modules} 모듈을 함께 봅니다.', { name: view.name ?? '', modules: link.modules.join(', ') })
    : t('연결된 프로젝트를 볼 수 없습니다. 프로젝트 상태를 확인해 주세요.');
  const unchanged = link?.project_id === projectId && JSON.stringify(link.modules) === JSON.stringify(modules);

  async function save(base: BaseWorldLink | null) {
    if (!view) return;
    setBusy(true); setNotice(''); setSaved(false);
    try {
      await saveBaseWorld(scope, base, view.digest);
      setSaved(true); setNotice(base ? t('기반 세계관을 연결했습니다. 변경 사항에서 project.yaml을 커밋하면 이력에 남습니다.') : t('연결을 해제했습니다. 변경 사항에서 project.yaml을 커밋하면 이력에 남습니다.'));
      setReload(value => value + 1);
    } catch (problem) {
      setNotice(apiMessage(problem));
      if (problem instanceof ApiError && problem.status === 412) setReload(value => value + 1);
    } finally { setBusy(false); }
  }
  function toggle(module: string) {
    setSaved(false);
    setModules(current => current.includes(module) ? current.filter(item => item !== module) : [...current, module]);
  }
  const changes = changesUrl(scope.projectId);
  return <div className="base-world-settings">
    <p>{summary}</p>
    <ChoiceMenu label={t('기반 프로젝트')} value={projectId} placeholder={link && !reachable ? t('볼 수 없는 프로젝트') : t('프로젝트 선택')} disabled={busy || !projects.length}
      choices={projects.map(item => ({ value: item.id, label: item.name }))} onChoose={value => { setProjectId(value); setModules(value === link?.project_id ? link.modules : []); setSaved(false); }} />
    {!projects.length && <p className="project-home-muted">{t('연결할 수 있는 다른 프로젝트가 없습니다.')}</p>}
    {available && <div role="group" aria-label={t('함께 볼 모듈')} className="base-world-modules">
      {available.length ? [...new Set([...available, ...modules])].map(module => <button key={module} type="button" aria-pressed={modules.includes(module)} disabled={busy || (!modules.includes(module) && modules.length >= maxModules)} onClick={() => toggle(module)}>{module}</button>)
        : <p className="project-home-muted">{t('이 프로젝트에는 아직 자료가 없습니다.')}</p>}
    </div>}
    <div className="project-settings-actions">
      <button type="button" disabled={busy || !reachable || !modules.length || unchanged} onClick={() => { void save({ project_id: projectId, modules }); }}>{link ? t('연결 바꾸기') : t('연결하기')}</button>
      {link && <button type="button" disabled={busy} onClick={() => { void save(null); }}>{t('연결 해제', undefined, 'base')}</button>}
    </div>
    {notice && <p role="status">{notice}{saved && <> <a href={changes} onClick={event => { if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return; event.preventDefault(); navigate(changes); }}>{t('변경 사항 열기')}</a></>}</p>}
  </div>;
}
