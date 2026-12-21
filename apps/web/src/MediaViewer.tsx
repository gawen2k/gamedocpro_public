import { createContext, useContext, useEffect, useLayoutEffect, useRef, useState, type ReactNode } from 'react';
import { createPortal } from 'react-dom';
import { mediaContentUrl, probeThumbnail, thumbnailSrcSet, type AssetView, type DocumentThumbnails, type MediaRoute, type ThumbnailProbe } from './media';
import { t } from './i18n';

type Scope = Pick<MediaRoute, 'projectId'>;
const maxRetries = 10;
export const DocumentThumbnailCache = createContext<DocumentThumbnails | null>(null);
type ReadyThumbnail = Extract<ThumbnailProbe, { kind: 'ready' }>;

function useThumbnailUrl(blob: Blob | undefined) {
  const [objectUrl, setObjectUrl] = useState<{ blob: Blob; url: string }>();
  useLayoutEffect(() => {
    if (!blob) { setObjectUrl(undefined); return; }
    const url = URL.createObjectURL(blob);
    setObjectUrl({ blob, url });
    return () => URL.revokeObjectURL(url);
  }, [blob]);
  return objectUrl && objectUrl.blob === blob ? objectUrl.url : undefined;
}

export function CachedThumbnail({ thumbnail }: { thumbnail: ReadyThumbnail }) {
  const url = useThumbnailUrl(thumbnail.blob);
  return <img className="media-image" src={url} alt="" width={thumbnail.width || undefined} height={thumbnail.height || undefined} />;
}

/**
 * Original view as a popup over the document (ADR 0117 section 4). The page does not change:
 * the image sits on a dimmed backdrop, and clicking the image or the backdrop, Esc or the close
 * button closes it. While open the page behind is inert and does not scroll, so only the popup
 * can be used. Screen state only: it loads the existing content URL and never changes
 * originals or history.
 */
export function MediaViewer({ route, view, onClose }: { route: Scope; view: AssetView; onClose: () => void }) {
  const [actual, setActual] = useState(false);
  const [failed, setFailed] = useState(false);
  const dialog = useRef<HTMLDivElement>(null);
  const closeButton = useRef<HTMLButtonElement>(null);
  const closeRef = useRef(onClose); closeRef.current = onClose;
  useEffect(() => {
    // Lock the page behind: no pointer, focus, assistive technology or scrolling until closed.
    const root = document.getElementById('root');
    const wasInert = root?.inert ?? false;
    if (root) root.inert = true;
    document.documentElement.classList.add('media-viewer-open');
    return () => { if (root) root.inert = wasInert; document.documentElement.classList.remove('media-viewer-open'); };
  }, []);
  useEffect(() => {
    closeButton.current?.focus();
    function key(event: KeyboardEvent) {
      if (event.isComposing || event.keyCode === 229) return;
      if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); closeRef.current(); return; }
      if (event.key !== 'Tab' || !dialog.current) return;
      // Keep focus inside the popup.
      const items = [...dialog.current.querySelectorAll<HTMLElement>('button, a[href]')].filter(item => !item.hasAttribute('disabled'));
      if (!items.length) return;
      const first = items[0], last = items[items.length - 1];
      const inside = dialog.current.contains(document.activeElement);
      if (event.shiftKey && (document.activeElement === first || !inside)) { event.preventDefault(); last.focus(); }
      else if (!event.shiftKey && (document.activeElement === last || !inside)) { event.preventDefault(); first.focus(); }
    }
    document.addEventListener('keydown', key, true);
    return () => document.removeEventListener('keydown', key, true);
  }, []);
  const title = view.asset.title;
  return createPortal(<div ref={dialog} className="media-viewer click-outside-ignore" role="dialog" aria-modal="true" aria-label={t('{title} 원본 보기', { title })}
    onClick={event => { if (event.target === event.currentTarget) onClose(); }}>
    <div className="media-viewer-bar">
      <span className="media-viewer-title">{title}</span>
      <div className="media-viewer-actions">
        <div role="group" aria-label={t('보기 크기')}>
          <button type="button" aria-pressed={!actual} onClick={() => setActual(false)}>{t('화면에 맞춤')}</button>
          <button type="button" aria-pressed={actual} onClick={() => setActual(true)}>{t('실제 크기')}</button>
        </div>
        <a href={mediaContentUrl(route, view.asset.id, true)} download={view.asset.original_filename ?? title}>{t('원본 내려받기')}</a>
        <button ref={closeButton} type="button" className="media-viewer-close" aria-label={t('닫기')} onClick={onClose}>{t('닫기')}</button>
      </div>
    </div>
    <div className={`media-viewer-stage${actual ? ' media-viewer-actual' : ''}`} onClick={event => { if (event.target === event.currentTarget) onClose(); }}>
      {failed
        ? <p role="alert" className="media-viewer-error">{t('이 브라우저에서 원본을 표시할 수 없습니다. 원본 파일은 보존돼 있습니다. 원본을 내려받아 확인해 주세요.')}</p>
        : <img src={mediaContentUrl(route, view.asset.id)} alt={title} title={t('클릭하면 닫힙니다')} onClick={onClose} onError={() => setFailed(true)} />}
    </div>
  </div>, document.body);
}

/**
 * A document image as a server-made thumbnail; click, Enter or Space opens the original.
 * Without a generator on the server the original shows as before (`fallback`).
 */
export function MediaThumbnail({ route, view, sizes, fallback, cacheKey, interactive = true }: { route: Scope; view: AssetView; sizes: string; fallback: ReactNode; cacheKey?: string; interactive?: boolean }) {
  const cache = useContext(DocumentThumbnailCache);
  const cached = cacheKey ? cache?.get(cacheKey) : undefined;
  const [state, setState] = useState<ThumbnailProbe | { kind: 'loading' }>({ kind: 'loading' });
  const [imageFailed, setImageFailed] = useState(false);
  const [open, setOpen] = useState(false);
  const trigger = useRef<HTMLButtonElement>(null);
  const returnFocus = useRef(false);
  const assetId = view.asset.id;
  // The page is inert while the viewer is open, so return focus once it has unmounted.
  useEffect(() => { if (!open && returnFocus.current) { returnFocus.current = false; trigger.current?.focus(); } }, [open]);
  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    let tries = 0;
    setState({ kind: 'loading' }); setImageFailed(false);
    const previous = cacheKey ? cache?.get(cacheKey) : undefined;
    async function run() {
      try {
        const result = await probeThumbnail(route, assetId, controller.signal, previous);
        if (controller.signal.aborted) return;
        if (result.kind === 'pending') {
          if (tries++ < maxRetries) { timer = setTimeout(() => { void run(); }, result.retry * 1000); return; }
          if (!previous) setState({ kind: 'unavailable', reason: 'pending' });
          return;
        }
        if (previous && result.kind === 'unavailable' && /^http_5\d\d$/.test(result.reason)) return;
        if (cacheKey) {
          if (result.kind === 'ready') cache?.store(cacheKey, result);
          else cache?.remove(cacheKey);
        }
        setImageFailed(false);
        setState(result);
      } catch {
        if (!controller.signal.aborted && !previous) setState({ kind: 'unavailable', reason: 'network' });
      }
    }
    void run();
    return () => { controller.abort(); if (timer) clearTimeout(timer); };
  }, [route.projectId, assetId, view.asset.blob.sha256, cache, cacheKey]);
  const ready = state.kind === 'ready' ? state : state.kind === 'loading' ? cached : undefined;
  const url = useThumbnailUrl(ready?.blob);
  function close() { returnFocus.current = true; setOpen(false); }
  const viewer = open && <MediaViewer route={route} view={view} onClose={close} />;
  if (state.kind === 'loading' && !ready) return <div className="media-thumb-placeholder" role="status">{t('미리보기를 불러오는 중…')}</div>;
  if (state.kind === 'original') return <>{fallback}</>;
  if (state.kind === 'missing') return <p role="alert" className="doc-warning">{t('원본 파일이 누락됐습니다. 저장 상태를 확인해 주세요.')}</p>;
  if (state.kind === 'unavailable' && ['http_401', 'http_403', 'http_404'].includes(state.reason)) {
    return <p role="alert" className="doc-warning">{t('이미지에 접근할 수 없습니다.')}</p>;
  }
  if (!ready || imageFailed) return <>
    <div className="media-thumb-placeholder media-thumb-unavailable" data-reason={state.kind === 'unavailable' ? state.reason : 'image'}>
      <p>{t('미리보기를 만들 수 없음')}</p>
      {interactive && <button ref={trigger} type="button" aria-haspopup="dialog" onClick={() => setOpen(true)}>{t('원본 보기')}</button>}
    </div>
    {viewer}
  </>;
  const thumbnail = <>
    <img className="media-image" src={url}
      srcSet={state.kind === 'ready' && url ? thumbnailSrcSet(route, assetId, ready.etag, url) : undefined} sizes={sizes} alt={view.asset.title}
      width={ready.width || undefined} height={ready.height || undefined} decoding="async" loading={state.kind === 'ready' ? 'lazy' : 'eager'} draggable={interactive ? undefined : false} onError={() => setImageFailed(true)} />
    {ready.animated && <span className="media-thumb-badge">{t('움직이는 이미지')}</span>}
  </>;
  if (!interactive) return <div className="media-thumb">{thumbnail}</div>;
  return <>
    <button ref={trigger} type="button" className="media-thumb" aria-haspopup="dialog" aria-label={t('{title} 원본 보기', { title: view.asset.title })} onClick={() => setOpen(true)}>
      {thumbnail}
    </button>
    {viewer}
  </>;
}
