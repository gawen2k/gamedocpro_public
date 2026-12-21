import { useCallback, useEffect, useId, useRef, useState, type MouseEvent, type PointerEvent, type ReactNode } from 'react';
import { isComposing } from './editor';
import { mediaAligns, mediaLayout, mediaWidths, maximumMediaWidth, minimumMediaWidth, type MediaAlign, type MediaLayout, type MediaWidth } from './mediaLayout';
import type { Block } from './types';
import { t } from './i18n';

const textLabels = { text_above: t('이미지 위 텍스트'), body: t('이미지 옆 텍스트'), text_below: t('이미지 아래 텍스트') };
const alignLabels = { left: t('왼쪽'), center: t('가운데'), right: t('오른쪽') };
type TextPosition = keyof typeof textLabels;
const textPositions = Object.keys(textLabels) as TextPosition[];
type TextMove = { from: TextPosition; to: TextPosition };
type TextDrag = { from: TextPosition; pointerId: number; start: Point; moved: boolean };
export type MediaSectionChange = Partial<MediaLayout & Record<TextPosition, string>>;
type Drag = { pointerId: number; startX: number; startIndex: number; step: number };

type Point = { x: number; y: number };
type Resize = { initialWidth: number; startDistance: number } & (
  { kind: 'mouse'; pointerId: number; origin: Point } | { kind: 'touch' }
);
const distance = (first: Point, second: Point) => Math.hypot(second.x - first.x, second.y - first.y);

function percentageWidth(percent: number): MediaWidth {
  return `${Math.round(percent * 100) / 100}%`;
}

function LayoutCheckbox({ checked, children, onSelect }: {
  checked: boolean; children: ReactNode; onSelect: () => void;
}) {
  return <button type="button" className="media-layout-checkbox" role="checkbox" aria-checked={checked} onClick={onSelect}>
    <span aria-hidden="true">{checked ? '✓' : ''}</span>{children}
  </button>;
}

function SectionText({ position, label, value, active, locked, moveSource, dropTarget, onEdit, onChange, onMove }: {
  position: TextPosition; label: string; value: string; active: boolean; locked: boolean;
  moveSource: TextPosition | null; dropTarget: boolean;
  onEdit: () => void; onChange: (value: string) => void; onMove: (event: MouseEvent<HTMLButtonElement>) => void;
}) {
  const initialValue = useRef(value);
  if (!active) initialValue.current = value;
  const initialize = useCallback((element: HTMLDivElement | null) => {
    if (element) {
      element.textContent = initialValue.current;
      element.focus();
    }
  }, []);
  return <div className="media-section-text-region" data-text-position={position} data-drop-target={dropTarget}>
    {active ? <div ref={initialize} className="media-section-text-editor" role="textbox" aria-label={label} aria-multiline="true"
      contentEditable={locked ? false : 'plaintext-only'} aria-readonly={locked}
      onInput={event => {
        const editor = event.currentTarget;
        // The browser leaves a line break in an emptied editable element for the caret.
        onChange(editor.childNodes.length === 1 && editor.firstChild?.nodeName === 'BR' ? '' : editor.innerText);
      }} /> : value && <div className="media-section-text-preview">{value}</div>}
    <div className="media-section-text-controls" data-choosing={moveSource !== null}>
      {!active && !moveSource && <button type="button" className="media-section-text-action" data-text-edit
        aria-label={value ? t('{label} 변경', { label }) : t('{label} 추가', { label })} disabled={locked}
        onClick={onEdit}>{value ? t('텍스트 변경') : t('텍스트 추가')}</button>}
      {(value.trim() || moveSource) && <button type="button"
        className="media-section-text-action media-section-text-move" data-text-handle={moveSource ? undefined : ''}
        aria-label={moveSource === position ? t('텍스트 이동 취소') : moveSource ? t('{label} 위치로 이동', { label }) : t('{label} 이동', { label })}
        disabled={locked} onClick={onMove}>
        {moveSource === position ? t('이동 취소') : moveSource ? t('여기로 이동') : t('이동')}
      </button>}
    </div>
  </div>;
}

function TextMoveDialog({ label, onChoose }: {
  label: string; onChoose: (choice: 'merge' | 'replace' | 'cancel') => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const cancel = useRef<HTMLButtonElement>(null);
  const title = useId();
  const description = useId();
  useEffect(() => {
    const node = dialog.current;
    node?.showModal();
    cancel.current?.focus();
    return () => node?.close();
  }, []);
  return <dialog ref={dialog} className="media-section-move-dialog" aria-labelledby={title} aria-describedby={description}
    onCancel={event => { event.preventDefault(); onChoose('cancel'); }}>
    <h2 id={title}>{t('텍스트를 어떻게 옮길까요?')}</h2>
    <p id={description}>{t('{label}에 이미 내용이 있습니다.', { label })}</p>
    <div className="media-form-actions">
      <button ref={cancel} type="button" onClick={() => onChoose('cancel')}>{t('취소')}</button>
      <button type="button" onClick={() => onChoose('replace')}>{t('대체')}</button>
      <button type="button" className="doc-primary" onClick={() => onChoose('merge')}>{t('병합')}</button>
    </div>
  </dialog>;
}

export function ImageSectionEditor({ block, preview, disabled, busy, uncertain, error, onSave, onCancel }: {
  block: Block; preview: (layout: MediaLayout) => ReactNode;
  disabled: boolean; busy: boolean; uncertain: boolean; error: string;
  onSave: (change: MediaSectionChange) => Promise<void>; onCancel: () => void;
}) {
  const originalLayout = mediaLayout(block.attrs);
  const originalText = { text_above: block.attrs.text_above ?? '', body: block.body, text_below: block.attrs.text_below ?? '' };
  const [layout, setLayout] = useState(originalLayout);
  const [draft, setDraft] = useState(originalText);
  const [activeText, setActiveText] = useState<TextPosition | null>(null);
  const [dragAlign, setDragAlign] = useState<MediaAlign | null>(null);
  const drag = useRef<Drag | null>(null);
  const [resizeWidth, setResizeWidth] = useState<number | null>(null);
  const resize = useRef<Resize | null>(null);
  const touches = useRef(new Map<number, Point>());
  const stage = useRef<HTMLDivElement>(null);
  const composing = useRef(false);
  const [moveSource, setMoveSource] = useState<TextPosition | null>(null);
  const [dropTarget, setDropTarget] = useState<TextPosition | null>(null);
  const [conflict, setConflict] = useState<TextMove | null>(null);
  const textDrag = useRef<TextDrag | null>(null);
  const suppressMoveClick = useRef(false);
  const locked = disabled || busy || uncertain;
  const align = dragAlign ?? layout.align ?? 'center';
  const side = align !== 'center';
  const change: MediaSectionChange = {
    ...(layout.align !== originalLayout.align ? { align: layout.align } : {}),
    ...(layout.width !== originalLayout.width ? { width: layout.width } : {}),
  };
  for (const position of textPositions) {
    if (draft[position] !== originalText[position]) change[position] = draft[position];
  }
  const textTooLong = textPositions.some(position => Array.from(change[position] ?? '').length > 2000);

  function selectAlign(value: MediaAlign) {
    setLayout(previous => ({ ...previous, align: value === 'center' && originalLayout.align === null ? null : value }));
  }
  function startGesture(event: PointerEvent<HTMLDivElement>) {
    if (locked || !stage.current || resize.current) return;
    const { pointerId, clientX, clientY, pointerType, button, isPrimary } = event;
    const point = { x: clientX, y: clientY };
    const stageWidth = stage.current.clientWidth;
    const imageWidth = event.currentTarget.querySelector('img')?.getBoundingClientRect().width ?? stageWidth;
    const initialWidth = layout.width ? Number.parseFloat(layout.width) : 100 * imageWidth / stageWidth;

    if (pointerType === 'touch') {
      touches.current.set(pointerId, point);
      const [first, second] = touches.current.values();
      if (second) {
        event.currentTarget.setPointerCapture(pointerId);
        drag.current = null;
        setDragAlign(null);
        resize.current = { kind: 'touch', initialWidth, startDistance: Math.max(1, distance(first, second)) };
        return;
      }
    }
    if (!isPrimary || (button !== 0 && !(pointerType === 'mouse' && button === 2))) return;
    event.currentTarget.setPointerCapture(pointerId);
    if (button === 2) {
      resize.current = { kind: 'mouse', pointerId, origin: point, initialWidth,
        startDistance: Math.max(1, stageWidth * initialWidth / 100) };
      return;
    }
    drag.current = { pointerId, startX: clientX, startIndex: mediaAligns.indexOf(align),
      step: Math.max(48, Math.min(120, stageWidth / 4)) };
  }
  function resizeMeasurement(event: PointerEvent<HTMLDivElement>) {
    const start = resize.current;
    if (!start) return null;
    let span: number;
    if (start.kind === 'mouse') {
      if (event.pointerId !== start.pointerId) return null;
      span = start.startDistance + event.clientX - start.origin.x + start.origin.y - event.clientY;
    } else {
      if (!touches.current.has(event.pointerId)) return null;
      touches.current.set(event.pointerId, { x: event.clientX, y: event.clientY });
      const [first, second] = touches.current.values();
      if (!second) return null;
      span = distance(first, second);
    }
    const percent = start.initialWidth * span / start.startDistance;
    return { percent: Math.max(minimumMediaWidth, Math.min(maximumMediaWidth, percent)),
      moved: Math.abs(span - start.startDistance) >= 4 };
  }
  function moveGesture(event: PointerEvent<HTMLDivElement>) {
    if (locked) return;
    const measurement = resizeMeasurement(event);
    if (measurement) {
      setResizeWidth(measurement.moved ? measurement.percent : null);
      return;
    }
    if (touches.current.has(event.pointerId)) {
      touches.current.set(event.pointerId, { x: event.clientX, y: event.clientY });
    }
    const value = draggedAlignment(event);
    if (value) setDragAlign(value);
  }
  function draggedAlignment(event: PointerEvent<HTMLDivElement>) {
    const start = drag.current;
    if (!start || start.pointerId !== event.pointerId) return null;
    const steps = Math.round(Math.abs(event.clientX - start.startX) / start.step);
    return mediaAligns[Math.min(2, Math.max(0, start.startIndex + steps * Math.sign(event.clientX - start.startX)))];
  }
  function endGesture(event: PointerEvent<HTMLDivElement>, commit: boolean) {
    const measurement = resizeMeasurement(event);
    touches.current.delete(event.pointerId);
    if (measurement) {
      resize.current = null;
      setResizeWidth(null);
      if (commit && !locked && measurement.moved) {
        setLayout(previous => ({ ...previous, width: percentageWidth(measurement.percent) }));
      }
      return;
    }
    const value = draggedAlignment(event);
    if (!value) return;
    drag.current = null;
    setDragAlign(null);
    if (commit && !locked && value !== (layout.align ?? 'center')) selectAlign(value);
  }

  function positionLabel(position: TextPosition) {
    return position === 'body' && !side ? t('이미지 기본 텍스트') : textLabels[position];
  }

  function focusTextControl(position: TextPosition, control: 'edit' | 'handle') {
    requestAnimationFrame(() => stage.current?.querySelector<HTMLButtonElement>(
      `[data-text-position="${position}"] [data-text-${control}]`,
    )?.focus());
  }

  function applyMove({ from, to }: TextMove, merge = false) {
    setActiveText(null);
    setDraft(previous => {
      const existing = previous[to];
      const separator = existing.endsWith('\n\n') ? '' : existing.endsWith('\n') ? '\n' : '\n\n';
      return { ...previous, [from]: '', [to]: merge ? existing + separator + previous[from] : previous[from] };
    });
    focusTextControl(to, 'edit');
  }

  function requestMove(from: TextPosition, to: TextPosition) {
    if (locked || composing.current || from === to || !draft[from].trim()) return;
    setMoveSource(null);
    if (draft[to].trim()) setConflict({ from, to });
    else applyMove({ from, to });
  }

  function finishConflict(choice: 'merge' | 'replace' | 'cancel') {
    if (!conflict) return;
    setConflict(null);
    if (choice === 'cancel' || locked) focusTextControl(conflict.from, 'handle');
    else applyMove(conflict, choice === 'merge');
  }

  function textPosition(element: Element | null) {
    const region = element?.closest<HTMLElement>('[data-text-position]');
    return region && stage.current?.contains(region) ? region.dataset.textPosition as TextPosition : null;
  }

  function startTextDrag(event: PointerEvent<HTMLDivElement>) {
    if (locked || moveSource || !event.isPrimary || event.button !== 0 || composing.current) return;
    const handle = (event.target as Element).closest<HTMLButtonElement>('[data-text-handle]');
    const from = textPosition(handle);
    if (!handle || !from) return;
    suppressMoveClick.current = false;
    textDrag.current = { from, pointerId: event.pointerId, start: { x: event.clientX, y: event.clientY }, moved: false };
    handle.setPointerCapture(event.pointerId);
  }

  function updateTextDrag(event: PointerEvent<HTMLDivElement>) {
    const current = textDrag.current;
    if (!current || current.pointerId !== event.pointerId) return;
    current.moved ||= distance(current.start, { x: event.clientX, y: event.clientY }) >= 6;
    const to = current.moved ? textPosition(document.elementFromPoint(event.clientX, event.clientY)) : null;
    setDropTarget(to && to !== current.from ? to : null);
    return to;
  }

  function finishTextDrag(event: PointerEvent<HTMLDivElement>, commit: boolean) {
    const current = textDrag.current;
    if (!current || current.pointerId !== event.pointerId) return;
    const to = commit ? updateTextDrag(event) : null;
    textDrag.current = null;
    setDropTarget(null);
    suppressMoveClick.current = current.moved;
    if (to) requestMove(current.from, to);
  }

  function textRegion(position: TextPosition) {
    return <SectionText key={position} position={position} label={positionLabel(position)} value={draft[position]}
      active={activeText === position} locked={locked} moveSource={moveSource} dropTarget={dropTarget === position}
      onEdit={() => setActiveText(position)}
      onChange={value => setDraft(previous => ({ ...previous, [position]: value }))}
      onMove={event => {
        if (event.detail && suppressMoveClick.current) { suppressMoveClick.current = false; return; }
        if (composing.current) return;
        if (moveSource === position) setMoveSource(null);
        else if (moveSource) requestMove(moveSource, position);
        else setMoveSource(position);
      }} />;
  }

  return <form className="media-section-editor" aria-label={t('이미지 블록 편집')} onSubmit={event => {
    event.preventDefault();
    if (!busy && !disabled && !composing.current && !drag.current && !resize.current && !textDrag.current && !moveSource && !conflict && !textTooLong) void onSave(change);
  }} onCompositionStart={() => { composing.current = true; }} onCompositionEnd={() => { composing.current = false; }}
  onKeyDown={event => {
    if (event.key === 'Escape' && moveSource && !isComposing(event.nativeEvent)) {
      event.preventDefault();
      setMoveSource(null);
      focusTextControl(moveSource, 'handle');
    }
    if (event.key === 'Enter' && isComposing(event.nativeEvent) && event.target instanceof HTMLButtonElement) event.preventDefault();
  }}>
    <fieldset className="media-section-options" disabled={locked}>
      <div role="group" aria-label={t('이미지 위치')}><span aria-hidden="true">{t('위치')}</span>
        {mediaAligns.map(value => <LayoutCheckbox key={value} checked={value === align} onSelect={() => selectAlign(value)}>{alignLabels[value]}</LayoutCheckbox>)}
      </div>
      <div role="group" aria-label={t('이미지 크기')}><span aria-hidden="true">{t('크기')}</span>
        {[null, ...mediaWidths].map(value => <LayoutCheckbox key={value ?? 'auto'} checked={value === layout.width}
          onSelect={() => setLayout(previous => ({ ...previous, width: value }))}>{value ?? t('자동')}</LayoutCheckbox>)}
        {layout.width && !mediaWidths.some(width => width === layout.width) && <output aria-label={t('현재 이미지 크기')}>{layout.width}</output>}
      </div>
    </fieldset>
    <div className="media-section-stage" ref={stage} onPointerDown={startTextDrag} onPointerMove={updateTextDrag}
      onPointerUp={event => finishTextDrag(event, true)} onPointerCancel={event => finishTextDrag(event, false)}
      onLostPointerCapture={event => finishTextDrag(event, false)}>
      {textRegion('text_above')}
      <div className="media-section-stage-row" data-align={align}>
        <div className="media-section-drag" data-dragging={dragAlign !== null} data-resizing={resizeWidth !== null}
          data-sized={resizeWidth !== null || layout.width !== null}
          aria-label={t('이미지 위치와 크기 조절')} title={t('좌우 드래그로 이동 · 우클릭 드래그 또는 두 손가락으로 크기 조절')}
          style={{ width: resizeWidth !== null ? percentageWidth(resizeWidth) : layout.width ?? (side ? '50%' : '100%') }}
          onContextMenu={event => { if (!locked) event.preventDefault(); }}
          onPointerDown={startGesture} onPointerMove={moveGesture}
          onPointerUp={event => endGesture(event, true)}
          onPointerCancel={event => endGesture(event, false)}
          onLostPointerCapture={event => endGesture(event, false)}>
          {preview(layout)}
        </div>
        {textRegion('body')}
      </div>
      {textRegion('text_below')}
    </div>
    {conflict && <TextMoveDialog label={positionLabel(conflict.to)} onChoose={finishConflict} />}
    {(error || textTooLong) && <p className="doc-error" role="alert">
      {error || t('텍스트는 위치별로 2,000자까지 저장할 수 있습니다.')}
    </p>}
    <div className="media-form-actions">
      <button type="button" disabled={busy || uncertain} onClick={onCancel}>{t('취소')}</button>
      <button type="submit" className="doc-primary" disabled={disabled || busy || !Object.keys(change).length || !!moveSource || !!conflict || textTooLong}>
        {busy ? t('저장 중…') : uncertain ? t('같은 요청 다시 시도') : t('블록 저장')}
      </button>
    </div>
  </form>;
}
