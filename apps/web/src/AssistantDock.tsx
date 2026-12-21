import { lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState, type KeyboardEvent, type PointerEvent } from 'react';
import type { AssistantScope } from './assistant';
import { MOBILE_BREAKPOINT } from './sidebarWidth';
import './assistant.css';
import { t } from './i18n';

const AssistantPanel = lazy(() => import('./AssistantPanel'));

export const ASSISTANT_OPEN_STORAGE_KEY = 'gdp.assistant-open.v1';
export const ASSISTANT_WIDTH_STORAGE_KEY = 'gdp.assistant-width.v1';
export const DEFAULT_ASSISTANT_WIDTH = 420;
export const MIN_ASSISTANT_WIDTH = 320;
/** Width of the collapsed rail; the same as the collapsed left project sidebar. */
export const ASSISTANT_RAIL_WIDTH = 28;
const MIN_CONTENT_WIDTH = 480;
const KEY_STEP = 16;

/** The widest dock that still leaves the page content usable. */
export function maxAssistantWidth(viewportWidth: number): number {
  if (!Number.isFinite(viewportWidth) || viewportWidth <= MOBILE_BREAKPOINT) return DEFAULT_ASSISTANT_WIDTH;
  return Math.max(MIN_ASSISTANT_WIDTH, Math.min(Math.floor(viewportWidth * 0.6), viewportWidth - MIN_CONTENT_WIDTH));
}
export function clampAssistantWidth(width: number, viewportWidth: number): number {
  if (!Number.isFinite(width)) return DEFAULT_ASSISTANT_WIDTH;
  return Math.max(MIN_ASSISTANT_WIDTH, Math.min(Math.round(width), maxAssistantWidth(viewportWidth)));
}
function viewport() { return typeof window === 'undefined' ? 1280 : window.innerWidth; }
function remember(key: string, value: string) { try { localStorage.setItem(key, value); } catch { /* browser-only preference */ } }
function recall(key: string) { try { return localStorage.getItem(key); } catch { return null; } }
function savedWidth() {
  const raw = recall(ASSISTANT_WIDTH_STORAGE_KEY);
  return raw === null ? DEFAULT_ASSISTANT_WIDTH : clampAssistantWidth(Number(raw), viewport());
}

/**
 * The AI 도우미 docked on the right, opened and closed like the left project sidebar:
 * collapsed it is a narrow rail, expanded it pushes the page and can be resized from its
 * left edge. The open state and width are remembered in this browser. On narrow screens it
 * has no rail and covers the screen while open.
 */
export default function AssistantDock({ projectId, openRequest, navigate }: { projectId: string; openRequest: number; navigate: (href: string) => void }) {
  const scope = useMemo<AssistantScope>(() => ({ projectId }), [projectId]);
  const [mobile, setMobile] = useState(() => viewport() <= MOBILE_BREAKPOINT);
  const [open, setOpen] = useState(() => viewport() > MOBILE_BREAKPOINT && recall(ASSISTANT_OPEN_STORAGE_KEY) === '1');
  const [mounted, setMounted] = useState(open);
  const [width, setWidth] = useState(savedWidth);
  const [resizing, setResizing] = useState(false);
  const [focusRequest, setFocusRequest] = useState(0);
  const handled = useRef(0);
  const rail = useRef<HTMLButtonElement>(null);
  const railFocus = useRef(false);
  const dragCleanup = useRef<(() => void) | null>(null);

  const expand = useCallback(() => {
    setOpen(true); setMounted(true); setFocusRequest(value => value + 1);
    if (viewport() > MOBILE_BREAKPOINT) remember(ASSISTANT_OPEN_STORAGE_KEY, '1');
  }, []);
  const collapse = useCallback(() => {
    railFocus.current = true; setOpen(false);
    if (viewport() > MOBILE_BREAKPOINT) remember(ASSISTANT_OPEN_STORAGE_KEY, '0');
  }, []);

  // The ⋯ menu's "AI 도우미" (or any open request) expands the dock and moves focus into it.
  useEffect(() => {
    if (openRequest === handled.current) return;
    handled.current = openRequest; expand();
  }, [openRequest, expand]);

  useEffect(() => { if (!open && railFocus.current) { railFocus.current = false; rail.current?.focus({ preventScroll: true }); } }, [open]);

  useEffect(() => {
    const resized = () => {
      const narrow = viewport() <= MOBILE_BREAKPOINT;
      setMobile(narrow);
      setWidth(current => clampAssistantWidth(current, viewport()));
    };
    window.addEventListener('resize', resized);
    return () => { window.removeEventListener('resize', resized); dragCleanup.current?.(); };
  }, []);

  // Push the page instead of covering it (wide screens only).
  const docked = !mobile;
  const reserved = open ? width : ASSISTANT_RAIL_WIDTH;
  useEffect(() => {
    if (!docked) return;
    const rootStyle = document.documentElement.style;
    rootStyle.setProperty('--assistant-dock', `${reserved}px`); document.body.classList.add('assistant-docked');
    return () => { rootStyle.removeProperty('--assistant-dock'); document.body.classList.remove('assistant-docked'); };
  }, [docked, reserved]);

  function commit(next: number) {
    const clamped = clampAssistantWidth(next, viewport());
    setWidth(clamped); remember(ASSISTANT_WIDTH_STORAGE_KEY, String(clamped));
  }
  function startResize(event: PointerEvent<HTMLDivElement>) {
    if (event.button !== 0) return;
    event.preventDefault();
    const startX = event.clientX; const startWidth = width; let latest = width;
    setResizing(true);
    const move = (moved: globalThis.PointerEvent) => { latest = clampAssistantWidth(startWidth + startX - moved.clientX, viewport()); setWidth(latest); };
    const stop = () => {
      window.removeEventListener('pointermove', move); window.removeEventListener('pointerup', stop); window.removeEventListener('pointercancel', stop);
      dragCleanup.current = null; setResizing(false); commit(latest);
    };
    dragCleanup.current?.(); dragCleanup.current = stop;
    window.addEventListener('pointermove', move); window.addEventListener('pointerup', stop); window.addEventListener('pointercancel', stop);
  }
  function resizeKey(event: KeyboardEvent<HTMLDivElement>) {
    if (event.key === 'ArrowLeft') { event.preventDefault(); commit(width + KEY_STEP); }
    else if (event.key === 'ArrowRight') { event.preventDefault(); commit(width - KEY_STEP); }
    else if (event.key === 'Home') { event.preventDefault(); commit(DEFAULT_ASSISTANT_WIDTH); }
  }
  function escape(event: KeyboardEvent<HTMLElement>) {
    if (event.key !== 'Escape' || event.defaultPrevented || event.nativeEvent.isComposing) return;
    event.preventDefault(); event.stopPropagation(); collapse();
  }

  const mobileToggle = mobile && !open ? <button ref={rail} type="button" className="assistant-trigger assistant-mobile-toggle"
    aria-expanded="false" onClick={expand}>{t('AI 도우미 펼치기')}</button> : null;
  return <>{mobileToggle}<aside hidden={mobile && !open} className={`assistant-dock ${open ? 'open' : 'closed'}${mobile ? ' mobile' : ''}${resizing ? ' resizing' : ''}`} aria-label={t('AI 도우미')} style={open && !mobile ? { width } : undefined} onKeyDown={escape}>
    {!open && !mobile && <button ref={rail} type="button" className="assistant-rail-toggle" aria-label={t('AI 도우미 펼치기')} title={t('AI 도우미 펼치기')} aria-expanded="false" onClick={expand}>
      <span aria-hidden="true">‹</span><span className="assistant-rail-label" aria-hidden="true">{t('AI 도우미')}</span>
    </button>}
    {open && !mobile && <div
      role="separator"
      aria-orientation="vertical"
      aria-label={t('AI 도우미 너비 조절')}
      aria-valuemin={MIN_ASSISTANT_WIDTH}
      aria-valuemax={maxAssistantWidth(viewport())}
      aria-valuenow={width}
      tabIndex={0}
      title={t('드래그하여 너비 조절 · 더블클릭으로 기본값 복원')}
      className={`assistant-resizer${resizing ? ' is-resizing' : ''}`}
      onPointerDown={startResize}
      onDoubleClick={() => commit(DEFAULT_ASSISTANT_WIDTH)}
      onKeyDown={resizeKey}
    />}
    {mounted && <div className="assistant-dock-body" hidden={!open}>
      <Suspense fallback={<p role="status">{t('AI 도우미를 불러오는 중…')}</p>}>
        <AssistantPanel scope={scope} onCollapse={collapse} navigate={navigate} focusRequest={focusRequest} />
      </Suspense>
    </div>}
  </aside></>;
}
