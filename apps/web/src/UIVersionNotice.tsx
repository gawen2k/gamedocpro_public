import { useEffect, useRef, useState } from 'react';
import { loadedUIAssets, monitorUIVersion, type UIRefreshState } from './uiVersion';
import { t } from './i18n';
import './ui-version.css';

const initialAssets = loadedUIAssets(document);

export default function UIVersionNotice({ onLocationCleaned }: { onLocationCleaned: () => void }) {
  const [state, setState] = useState<UIRefreshState>('idle');
  const monitor = useRef<ReturnType<typeof monitorUIVersion> | null>(null);
  const locationCleaned = useRef(onLocationCleaned); locationCleaned.current = onLocationCleaned;
  useEffect(() => {
    const watcher = monitorUIVersion({ assets: initialAssets, onState: setState, onLocationCleaned: () => locationCleaned.current() });
    monitor.current = watcher;
    return () => { monitor.current = null; watcher.stop(); };
  }, []);
  if (state === 'idle') return null;
  return <aside className="ui-version-notice" aria-label={t('새 버전 안내')}>
    <p role="status" aria-live="polite">{state === 'reloading' ? t('새 버전으로 갱신하고 있습니다…')
      : state === 'manual' ? t('자동 갱신을 완료하지 못했습니다. 현재 화면과 입력은 유지됩니다.')
        : t('새 버전이 준비됐습니다. 입력과 진행 중인 작업을 마치면 자동으로 갱신합니다.')}</p>
    {state === 'manual' && <button type="button" onClick={() => monitor.current?.retry()}>{t('갱신 다시 시도')}</button>}
  </aside>;
}
