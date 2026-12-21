import { useEffect, useState } from 'react';
import { apiMessage } from './apiError';
import { t } from './i18n';
import { workspaceRequest } from './workspace';
import SheetWorkspace from './SheetWorkspace';
import type { SavedView, ViewRoute } from './views';

export default function ViewWorkspace({ route, navigate }: { route: ViewRoute; navigate: (url: string) => void }) {
  const [saved, setSaved] = useState<SavedView | null>(null); const [error, setError] = useState('');
  useEffect(() => {
    const controller = new AbortController(); setSaved(null); setError('');
    void workspaceRequest<SavedView>(route, `/views/${route.viewId}`, { signal: controller.signal }).then(value => { if (!controller.signal.aborted) setSaved(value); }).catch(problem => { if (!controller.signal.aborted) setError(apiMessage(problem)); });
    return () => controller.abort();
  }, [route.projectId, route.viewId]);
  if (!saved) return <main className="doc-main"><p role={error ? 'alert' : 'status'}>{error || t('저장된 보기를 불러오는 중…')}</p><a href="/main" onClick={event => { event.preventDefault(); navigate('/main'); }}>{t('프로젝트로 돌아가기')}</a></main>;
  return <SheetWorkspace route={{ ...route, sheetId: saved.view.sheet_id, rowId: null, columnId: null }} viewId={route.viewId} navigate={navigate} />;
}
