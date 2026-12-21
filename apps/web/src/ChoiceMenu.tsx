import { useEffect, useId, useRef, useState, type KeyboardEvent, type ReactNode } from 'react';
import { ChromeIcon } from './WorkspaceChrome';
import './choice-menu.css';

export type Choice = { value: string; label: string; disabled?: boolean };

/**
 * App-rendered single choice (instead of a native ``<select>``): a button that opens a list.
 * Arrow keys move, Enter/Space choose, Escape or Tab close and focus returns to the button.
 */
export default function ChoiceMenu({ label, value, choices, onChoose, disabled = false, placeholder = '', placement = 'down', className = '', prefix, chevron = true, title }: {
  label: string; value: string; choices: Choice[]; onChoose: (value: string) => void;
  disabled?: boolean; placeholder?: string; placement?: 'up' | 'down'; className?: string;
  /** Shown before the value inside the button (an icon or a state dot). */
  prefix?: ReactNode; chevron?: boolean; title?: string;
}) {
  const [open, setOpen] = useState(false);
  const id = useId();
  const wrap = useRef<HTMLDivElement>(null);
  const toggle = useRef<HTMLButtonElement>(null);
  const list = useRef<HTMLDivElement>(null);
  const selected = choices.find(choice => choice.value === value);

  useEffect(() => {
    if (!open) return;
    const items = options();
    (items.find(item => item.getAttribute('aria-selected') === 'true' && !item.disabled) ?? items.find(item => !item.disabled))?.focus({ preventScroll: true });
    const outside = (event: PointerEvent) => { if (event.target instanceof Node && !wrap.current?.contains(event.target)) setOpen(false); };
    document.addEventListener('pointerdown', outside, true);
    return () => document.removeEventListener('pointerdown', outside, true);
  }, [open]);
  useEffect(() => { if (disabled) setOpen(false); }, [disabled]);

  function options() { return [...(list.current?.querySelectorAll<HTMLButtonElement>('[role="option"]') ?? [])]; }
  function close(focus = true) { setOpen(false); if (focus) toggle.current?.focus({ preventScroll: true }); }
  function choose(choice: Choice) { if (choice.disabled) return; close(); if (choice.value !== value) onChoose(choice.value); }
  function move(event: KeyboardEvent<HTMLDivElement>) {
    const items = options().filter(item => !item.disabled);
    const index = items.indexOf(document.activeElement as HTMLButtonElement);
    let next: HTMLButtonElement | undefined;
    if (event.key === 'ArrowDown') next = items[Math.min(items.length - 1, index + 1)];
    else if (event.key === 'ArrowUp') next = items[Math.max(0, index - 1)];
    else if (event.key === 'Home') next = items[0];
    else if (event.key === 'End') next = items[items.length - 1];
    else if (event.key === 'Tab') { close(false); return; }
    else return;
    event.preventDefault(); next?.focus({ preventScroll: true });
  }
  function openWithKey(event: KeyboardEvent<HTMLButtonElement>) {
    if ((event.key === 'ArrowDown' || event.key === 'ArrowUp') && !open && !disabled) { event.preventDefault(); setOpen(true); }
  }

  // Escape closes an open list wherever focus is inside it (even when every choice is disabled).
  function escape(event: KeyboardEvent<HTMLDivElement>) {
    if (!open || event.key !== 'Escape' || event.nativeEvent.isComposing) return;
    event.preventDefault(); event.stopPropagation(); close();
  }

  return <div ref={wrap} className={`choice-menu ${placement} ${className}`.trim()} onKeyDown={escape}>
    <button ref={toggle} type="button" className="choice-menu-toggle" aria-label={`${label}: ${selected?.label ?? placeholder}`} title={title ?? selected?.label ?? placeholder} aria-haspopup="listbox" aria-expanded={open} aria-controls={open ? id : undefined} disabled={disabled} onClick={() => setOpen(previous => !previous)} onKeyDown={openWithKey}>
      {prefix}<span className="choice-menu-value">{selected?.label ?? placeholder}</span>{chevron && <ChromeIcon name="chev" size={14} />}
    </button>
    {open && <div ref={list} id={id} role="listbox" aria-label={label} className="choice-menu-list" onKeyDown={move}>
      {choices.map(choice => <button key={choice.value} type="button" role="option" aria-selected={choice.value === value} disabled={choice.disabled} onClick={() => choose(choice)}>
        <span>{choice.label}</span>{choice.value === value && <ChromeIcon name="check" size={14} />}
      </button>)}
    </div>}
  </div>;
}
