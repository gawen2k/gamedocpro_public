import { useCallback, useEffect, useId, useState, type MouseEvent } from 'react';
import { apiMessage } from './apiError';
import { baseWorldMarkdownLink, onBaseWorldSaved, readBaseWorld, type BaseWorldView } from './baseWorld';
import { TreeIcon } from './ProjectNavigator';
import type { StructureResource, StructureScope } from './projectStructure';
import { resourceUrl } from './projectTree';
import { ChromeIcon } from './WorkspaceChrome';
import { t } from './i18n';

/**
 * Read-only tree area for the linked modules of another project (ADR 0127). Links open that project
 * itself, so its own permissions apply there. A project without a link shows nothing.
 */
export default function BaseWorldSection({ scope, query, refreshKey, onOpen }: { scope: StructureScope; query: string; refreshKey: string | number | null; onOpen: (event: MouseEvent<HTMLAnchorElement>, url: string) => void }) {
  const [view, setView] = useState<BaseWorldView | null>(null);
  const [error, setError] = useState('');
  const [open, setOpen] = useState(true);
  const [revision, setRevision] = useState(0);
  const [notice, setNotice] = useState('');
  const id = useId();
  const reload = useCallback(() => setRevision(value => value + 1), []);
  useEffect(() => {
    const controller = new AbortController();
    readBaseWorld(scope, controller.signal)
      .then(value => { if (!controller.signal.aborted) { setView(value); setError(''); } })
      .catch(problem => { if (!controller.signal.aborted) setError(apiMessage(problem)); });
    return () => controller.abort();
  }, [scope.projectId, refreshKey, revision]);
  useEffect(() => onBaseWorldSaved(scope, reload), [scope.projectId, reload]);

  if (!view?.link) {
    return error ? <p role="status" className="project-tree-note">{t('기반 세계관 연결을 확인하지 못했습니다.')} {error} <button type="button" className="project-tree-reset" onClick={reload}>{t('다시 확인')}</button></p> : null;
  }
  const base: StructureScope = { projectId: view.link.project_id };
  const needle = query.trim().toLocaleLowerCase();
  const shown = view.resources.filter(item => !needle || item.title.toLocaleLowerCase().includes(needle));
  const modules = view.link.modules.filter(module => shown.some(item => item.module === module));
  async function copy(resource: StructureResource) {
    try { await navigator.clipboard.writeText(baseWorldMarkdownLink(base.projectId, resource)); setNotice(t('‘{title}’ 링크를 복사했습니다. 문서 본문에 붙여 넣으세요.', { title: resource.title })); }
    catch { setNotice(t('링크를 복사하지 못했습니다. 브라우저의 클립보드 권한을 확인해 주세요.')); }
  }
  const row = (resource: StructureResource) => {
    const url = resourceUrl(base, resource);
    return <li key={resource.id}><div className="project-tree-row base-world-row">
      <span className="project-tree-caret-space" />
      <a href={url} className="project-tree-link" title={`${view.name} · ${resource.title}`} onClick={event => onOpen(event, url)}><TreeIcon kind={resource.kind} /><span className="project-tree-label">{resource.title}</span></a>
      <button type="button" className="base-world-copy" aria-label={t('{title} 링크 복사', { title: resource.title })} title={t('본문에 넣을 링크 복사')} onClick={() => { void copy(resource); }}><ChromeIcon name="copy" size={14} /></button>
    </div></li>;
  };
  return <section className="base-world" aria-labelledby={id}>
    <h2 id={id}><button type="button" className="project-tree-row project-tree-group" aria-expanded={open} onClick={() => setOpen(value => !value)}>
      <span className="project-tree-caret" aria-hidden="true">{open ? '▾' : '▸'}</span><ChromeIcon name="link" size={15} /><span className="project-tree-label">{t('기반 세계관')}{view.name ? ` · ${view.name}` : ''}</span>
    </button></h2>
    {open && <>
      {view.state === 'inaccessible' && <p className="project-tree-note">{t('연결된 프로젝트를 볼 수 없습니다. 프로젝트 상태를 확인해 주세요.')}</p>}
      {view.state === 'unavailable' && <p role="status" className="project-tree-note">{t('연결된 프로젝트를 지금 읽을 수 없습니다.')} <button type="button" className="project-tree-reset" onClick={reload}>{t('다시 확인')}</button></p>}
      {view.state === 'available' && <>
        {modules.map(module => <div key={module}><p className="base-world-module">{module}</p><ul className="project-tree-list">{shown.filter(item => item.module === module).map(row)}</ul></div>)}
        {!needle && view.missing_modules.length > 0 && <p className="project-tree-note">{t('자료가 없는 모듈: {modules}', { modules: view.missing_modules.join(', ') })}</p>}
        {needle && !shown.length && <p className="project-tree-note">{t('일치하는 자료가 없습니다.')}</p>}
      </>}
      {notice && <p role="status" className="project-tree-note">{notice}</p>}
    </>}
  </section>;
}
