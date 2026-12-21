import { useCallback, useEffect, useId, useRef, useState, type ReactNode } from 'react';
import { openProjectSettings, openSystemSettings } from './settingsDialog';
import { t } from './i18n';
import './workspace-chrome.css';

/**
 * Mobile chrome shared by the document, sheet and media workspaces.
 * On desktop both pieces are invisible: the actions container uses
 * `display: contents` and the toggles are hidden, so the top bar is unchanged.
 */
const mobileQuery = '(max-width: 760px)';
/** An open editor keeps its focus and composition while a top bar menu is used. */
const editing = () => document.activeElement instanceof HTMLElement
  && (document.activeElement.isContentEditable || document.activeElement.matches('input, textarea, [contenteditable="true"]'));
const isMobile = () => typeof window.matchMedia === 'function' && window.matchMedia(mobileQuery).matches;

/**
 * Top bar actions; on mobile they collapse into one ⋯ menu.
 * With `menu`, the ⋯ toggle also shows on desktop and opens only those items
 * (project management), while the primary children stay inline.
 */
export function TopbarActions({ children, menu, menuLabel = t('프로젝트 관리') }: { children: ReactNode; menu?: ReactNode; menuLabel?: string }) {
  const [open, setOpen] = useState(false);
  const id = useId();
  const toggle = useRef<HTMLButtonElement>(null);
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!open) return;
    const outside = (event: PointerEvent) => {
      const target = event.target;
      if (target instanceof Node && !box.current?.contains(target) && !toggle.current?.contains(target)) setOpen(false);
    };
    // Escape closes only this menu; it must not also cancel an edit that is still open beneath it.
    const key = (event: KeyboardEvent) => { if (event.key === 'Escape') { event.stopPropagation(); setOpen(false); if (!editing()) toggle.current?.focus(); } };
    document.addEventListener('pointerdown', outside, true); document.addEventListener('keydown', key, true);
    return () => { document.removeEventListener('pointerdown', outside, true); document.removeEventListener('keydown', key, true); };
  }, [open]);
  useEffect(() => {
    if (!open || editing()) return;
    const scope = !isMobile() && menu ? box.current?.querySelector<HTMLElement>('.doc-topbar-manage') : box.current;
    scope?.querySelector<HTMLElement>('button:not(:disabled), a')?.focus();
  }, [open, menu]);
  return <>
    <button ref={toggle} type="button" className={`doc-topbar-more click-outside-ignore${menu ? ' doc-topbar-more-desktop' : ''}`} aria-label={t('작업 메뉴')} title={menu ? menuLabel : undefined} aria-haspopup="true" aria-expanded={open} aria-controls={id} onMouseDown={event => event.preventDefault()} onClick={() => setOpen(value => !value)}>⋯</button>
    {/* Choosing an action closes the menu after the action's own handler ran (bubbling order). */}
    <div ref={box} id={id} className={`doc-topbar-actions${open ? ' is-open' : ''}`} onClick={event => { if (event.target instanceof Element && event.target.closest('button, a')) setOpen(false); }}>
      {children}
      {menu && <div className="doc-topbar-manage" role="group" aria-label={menuLabel}>{menu}</div>}
    </div>
  </>;
}

/** Open state of the mobile navigation drawer; it closes when the route changes or on Escape. */
export function useWorkspaceDrawer(routeKey: string) {
  const [open, setOpen] = useState(false);
  useEffect(() => { setOpen(false); }, [routeKey]);
  useEffect(() => {
    if (!open) return;
    const key = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return;
      setOpen(false); document.querySelector<HTMLElement>('.doc-drawer-toggle')?.focus();
    };
    document.addEventListener('keydown', key);
    if (isMobile()) window.requestAnimationFrame(() => document.querySelector<HTMLElement>('.doc-drawer-open .doc-drawer-close')?.focus());
    return () => document.removeEventListener('keydown', key);
  }, [open]);
  return { open, setOpen, toggle: () => setOpen(value => !value), close: () => setOpen(false) };
}

export function DrawerToggle({ open, onToggle }: { open: boolean; onToggle: () => void }) {
  return <button type="button" className="doc-drawer-toggle" aria-expanded={open} aria-label={open ? t('프로젝트 탐색 닫기') : t('프로젝트 탐색 열기')} onClick={onToggle}>
    <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" aria-hidden="true"><path d="M4 6h16M4 12h16M4 18h10" /></svg><span>{t('탐색')}</span>
  </button>;
}

export function DrawerClose({ onClose }: { onClose: () => void }) {
  return <button type="button" className="doc-drawer-close" aria-label={t('프로젝트 탐색 닫기')} title={t('프로젝트 탐색 닫기')} onClick={onClose}><ChromeIcon name="close" size={17} /></button>;
}

export function DrawerBackdrop({ open, onClose }: { open: boolean; onClose: () => void }) {
  return open ? <div className="doc-drawer-backdrop" aria-hidden="true" onClick={onClose} /> : null;
}

export type ChromeIconName = 'alert' | 'search' | 'note' | 'history' | 'link' | 'pen' | 'image' | 'sheet' | 'more' | 'toc' | 'clip' | 'plus' | 'back' | 'chev' | 'doc' | 'folder' | 'changes' | 'refresh' | 'copy' | 'open' | 'monitor' | 'tag' | 'block' | 'expand' | 'close' | 'check' | 'trash' | 'gear';
const chromeIconPaths: Record<ChromeIconName, ReactNode> = {
  search: <><circle cx="10.5" cy="10.5" r="6" /><path d="m15.5 15.5 4.5 4.5" /></>,
  note: <><path d="M5 4h10l4 4v12H5z" /><path d="M9 12h6M9 16h4" /></>,
  history: <><path d="M4 12a8 8 0 1 0 3-6.2L4 8" /><path d="M4 4v4h4M12 8v4l3 2" /></>,
  link: <><path d="M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1" /><path d="M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1" /></>,
  pen: <path d="M4 20h4L19 9l-4-4L4 16zM14 6l4 4" />,
  image: <><rect x="3" y="5" width="18" height="14" rx="2" /><circle cx="9" cy="10" r="1.6" /><path d="m21 16-5-5-8 8" /></>,
  sheet: <><rect x="4" y="4" width="16" height="16" rx="2" /><path d="M4 10h16M4 15h16M10 4v16" /></>,
  more: <><circle cx="5" cy="12" r="1.3" /><circle cx="12" cy="12" r="1.3" /><circle cx="19" cy="12" r="1.3" /></>,
  toc: <path d="M9 6h11M9 12h11M9 18h11M4 6h.01M4 12h.01M4 18h.01" />,
  clip: <path d="m20 11-8.5 8.5a5 5 0 0 1-7-7L13 4a3.5 3.5 0 0 1 5 5l-8.5 8.5a2 2 0 0 1-3-3L14 7" />,
  plus: <path d="M12 5v14M5 12h14" />,
  back: <path d="M15 6l-6 6 6 6" />,
  chev: <path d="m7 10 5 5 5-5" />,
  doc: <><path d="M6 3h8l4 4v14H6z" /><path d="M14 3v4h4" /></>,
  folder: <path d="M3 7V5.5A2 2 0 0 1 5 3.5h5l2 3h7a2 2 0 0 1 2 2V19H3zM3 9h18" />,
  changes: <><path d="M14 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9z" /><path d="M14 3v6h6M9.5 13h5M12 10.5v5M9.5 17.5h5" /></>,
  refresh: <><path d="M20 12a8 8 0 1 1-2.3-5.6L20 8.5" /><path d="M20 4v4.5h-4.5" /></>,
  copy: <><rect x="8" y="8" width="12" height="12" rx="2" /><path d="M16 8V5a1 1 0 0 0-1-1H5a1 1 0 0 0-1 1v10a1 1 0 0 0 1 1h3" /></>,
  open: <path d="M14 4h6v6M20 4l-9 9M18 14v6H4V6h6" />,
  monitor: <><rect x="3" y="4" width="18" height="12" rx="2" /><path d="M12 16v4m-4 0h8" /></>,
  tag: <><path d="M20 12 12 20l-8-8V4h8z" /><circle cx="8" cy="8" r="1.3" /></>,
  block: <><rect x="4" y="5" width="16" height="14" rx="2" /><path d="M8 10h8M8 14h5" /></>,
  expand: <path d="M15 3h6v6M9 21H3v-6M21 3l-7 7M3 21l7-7" />,
  close: <path d="M18 6 6 18M6 6l12 12" />,
  alert: <path d="M12 3.5 21.5 20h-19zM12 10v4.5M12 17.5h.01" />,
  check: <path d="m5 12 5 5L20 7" />,
  trash: <path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13M10 11v5M14 11v5" />,
  gear: <><circle cx="12" cy="12" r="3" /><path d="M12 2.5v3M12 18.5v3M2.5 12h3M18.5 12h3M5.3 5.3l2.1 2.1M16.6 16.6l2.1 2.1M5.3 18.7l2.1-2.1M16.6 7.4l2.1-2.1" /></>,
};
export function ChromeIcon({ name, size = 17 }: { name: ChromeIconName; size?: number }) {
  return <svg className="chrome-icon" width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">{chromeIconPaths[name]}</svg>;
}

/** Small disclosure menu; choosing an item closes it and returns focus to the toggle. */
export function MenuButton({ label, children, className = '' }: { label: string; children: ReactNode; className?: string }) {
  const [open, setOpen] = useState(false);
  const id = useId();
  const wrap = useRef<HTMLDivElement>(null);
  const toggle = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (!open) return;
    const outside = (event: PointerEvent) => { if (event.target instanceof Node && !wrap.current?.contains(event.target)) setOpen(false); };
    // Escape closes only this menu (not a surrounding panel that also listens for Escape).
    const key = (event: KeyboardEvent) => { if (event.key === 'Escape') { event.stopPropagation(); setOpen(false); toggle.current?.focus(); } };
    // Opening keeps focus where it was (an editor may be composing); the items follow the toggle in tab order.
    document.addEventListener('pointerdown', outside, true); document.addEventListener('keydown', key, true);
    return () => { document.removeEventListener('pointerdown', outside, true); document.removeEventListener('keydown', key, true); };
  }, [open]);
  return <div ref={wrap} className={`chrome-menu-wrap ${className}`.trim()}>
    <button ref={toggle} type="button" className="chrome-menu-toggle click-outside-ignore" aria-label={label} title={label} aria-haspopup="true" aria-expanded={open} aria-controls={id} onMouseDown={event => event.preventDefault()} onClick={() => setOpen(value => !value)}><ChromeIcon name="more" /></button>
    {open && <div id={id} className="chrome-menu" role="group" aria-label={label} onClick={event => { if (event.target instanceof Element && event.target.closest('button, a')) setOpen(false); }}>{children}</div>}
  </div>;
}

/** Project and system settings entries for a ⋯ menu; both open as popups over the current screen. */
export function SettingsMenuItems({ scope, projectName }: { scope: { projectId: string }; projectName?: string }) {
  return <>
    <button type="button" className="settings-menu-item click-outside-ignore" onMouseDown={event => event.preventDefault()} onClick={() => openProjectSettings(scope, projectName)}>{t('프로젝트 설정')}</button>
    <button type="button" className="settings-menu-item click-outside-ignore" onMouseDown={event => event.preventDefault()} onClick={openSystemSettings}>{t('시스템 설정')}</button>
  </>;
}

/**
 * Transient workspace status notice state. Incrementing the notice id ensures
 * repeated identical messages (e.g. saving a title twice) restart the timer.
 */
export function useWorkspaceNotice() {
  const [entry, setEntry] = useState<{ id: number; message: string } | null>(null);
  const nextId = useRef(0);
  const setNotice = useCallback((message: string) => {
    setEntry(message ? { id: ++nextId.current, message } : null);
  }, []);
  const dismissNotice = useCallback(() => { setEntry(null); }, []);
  return { notice: entry?.message ?? '', noticeId: entry?.id ?? 0, setNotice, dismissNotice };
}

/**
 * Dismissible status notice banner that automatically clears after `durationMs`
 * (paused while hovered or focused) so completed save confirmations do not linger.
 */
export function WorkspaceNotice({ message, noticeId = 0, durationMs = 4000, onDismiss }: { message: string; noticeId?: number; durationMs?: number; onDismiss: () => void }) {
  const [paused, setPaused] = useState(false);
  const onDismissRef = useRef(onDismiss);
  onDismissRef.current = onDismiss;
  useEffect(() => { if (!message) setPaused(false); }, [message]);
  useEffect(() => {
    if (!message || paused || durationMs <= 0) return;
    const timer = window.setTimeout(() => { onDismissRef.current(); }, durationMs);
    return () => { window.clearTimeout(timer); };
  }, [message, noticeId, paused, durationMs]);
  if (!message) return null;
  return <div className="doc-notice" role="status" onMouseEnter={() => setPaused(true)} onMouseLeave={() => setPaused(false)} onFocus={() => setPaused(true)} onBlur={event => { if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setPaused(false); }}>
    <span className="doc-notice-text">{message}</span>
    <button type="button" className="doc-notice-close click-outside-ignore" aria-label={t('알림 닫기')} title={t('닫기')} onMouseDown={event => event.preventDefault()} onClick={onDismiss}><ChromeIcon name="close" size={14} /></button>
  </div>;
}
