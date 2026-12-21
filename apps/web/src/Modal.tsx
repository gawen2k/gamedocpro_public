import { useEffect, useRef, type ReactNode } from 'react';
import { focusPageHeading } from './focusPageHeading';
import { ChromeIcon } from './WorkspaceChrome';
import { t } from './i18n';
import './modal.css';

/**
 * Popup shell for settings screens: a dimmed backdrop, Escape or the close button closes it and
 * focus returns to where it was. Escape handled by an inner menu (stopPropagation) stays there.
 * With `brand` the header shows it instead of the title, which stays as the dialog's accessible name.
 */
export default function Modal({ title, description, onClose, children, className = '', labelledBy, brand }: { title: string; brand?: ReactNode; description?: ReactNode; onClose: () => void; children: ReactNode; className?: string; labelledBy?: string }) {
  const heading = useRef<HTMLHeadingElement>(null);
  const close = useRef(onClose); close.current = onClose;
  useEffect(() => {
    const previous = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const stopFocus = heading.current ? focusPageHeading(heading.current) : undefined;
    document.documentElement.classList.add('modal-open');
    const key = (event: KeyboardEvent) => { if (event.key === 'Escape' && !event.defaultPrevented && !event.isComposing) { event.preventDefault(); close.current(); } };
    window.addEventListener('keydown', key);
    return () => { stopFocus?.(); window.removeEventListener('keydown', key); document.documentElement.classList.remove('modal-open'); if (previous?.isConnected) previous.focus({ preventScroll: true }); };
  }, []);
  const headingId = labelledBy ?? 'modal-heading';
  return <div className="modal-backdrop" onMouseDown={event => { if (event.target === event.currentTarget) onClose(); }}>
    <div className={`modal-box ${className}`.trim()} role="dialog" aria-modal="true" aria-labelledby={headingId}>
      <header className="modal-header">
        <div>{brand}<h1 ref={heading} id={headingId} tabIndex={-1} className={brand ? 'sr-only' : undefined}>{title}</h1>{description && <p>{description}</p>}</div>
        <button type="button" className="modal-close" aria-label={t('{title} 닫기', { title })} title={t('닫기')} onClick={onClose}><ChromeIcon name="close" size={18} /></button>
      </header>
      <div className="modal-body">{children}</div>
    </div>
  </div>;
}
