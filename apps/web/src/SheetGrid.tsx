import { useCallback, useEffect, useMemo, useRef } from 'react';
import DataEditor, { CompactSelection, GridCellKind, type DataEditorRef, type GridCell, type GridSelection, type Item, type ProvideEditorComponent } from '@glideapps/glide-data-grid';
import '@glideapps/glide-data-grid/dist/index.css';
import { isComposing } from './editor';
import { mediaContentUrl } from './media';
import { t } from './i18n';
import { cellKey, displayScalar, scalarText, type CellDrafts, type CellSelection, type Column, type SheetRoute, type SheetRow } from './sheet';

export type SheetCellOverlayProps = Parameters<ProvideEditorComponent<GridCell>>[0] & { column: Column | undefined; report: (active: boolean) => void };
export function SheetCellOverlay({ value, onChange, onFinishedEditing, column, report, initialValue, isHighlighted }: SheetCellOverlayProps) {
  const composing = useRef(false); const latest = useRef(value); const input = useRef<HTMLTextAreaElement>(null);
  const change = (text: string) => { if (value.kind !== GridCellKind.Text) return; const next = { ...value, data: text, displayData: text }; latest.current = next; onChange(next); };
  useEffect(() => {
    report(true); input.current?.focus();
    if (initialValue !== undefined) { change(initialValue); input.current?.setSelectionRange(initialValue.length, initialValue.length); }
    else if (isHighlighted) input.current?.select();
    return () => report(false);
  }, [report]);
  if (value.kind !== GridCellKind.Text) return null;
  const events = {
    onCompositionStart: () => { composing.current = true; }, onCompositionEnd: () => { composing.current = false; },
    onKeyDown: (event: React.KeyboardEvent) => {
      if ((composing.current || isComposing(event.nativeEvent)) && ['Enter', 'Tab', 'Escape'].includes(event.key)) { event.stopPropagation(); if (event.key === 'Enter') event.preventDefault(); return; }
      if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); onFinishedEditing(undefined); }
      else if (event.key === 'Enter' && !event.shiftKey) { event.preventDefault(); event.stopPropagation(); onFinishedEditing(latest.current, [0, 1]); }
      else if (event.key === 'Tab') { event.preventDefault(); event.stopPropagation(); onFinishedEditing(latest.current, [event.shiftKey ? -1 : 1, 0]); }
    },
  };
  if (column?.kind === 'enum' || column?.kind === 'boolean') return <select aria-label={t('시트 셀 편집기')} autoFocus value={value.data} onChange={event => change(event.target.value)} {...events}>
    {column.kind === 'boolean' ? <><option value="true">true</option><option value="false">false</option></> : column.constraints?.enum_values?.map(item => <option key={item} value={item}>{item}</option>)}
  </select>;
  return <textarea ref={input} aria-label={t('시트 셀 편집기')} data-column-id={column?.id} value={value.data} spellCheck={false} onChange={event => change(event.target.value)} {...events} />;
}

export interface SheetGridProps {
  height?: number; route: SheetRoute; rows: SheetRow[]; columns: Column[]; drafts: CellDrafts;
  selected: CellSelection | null; selectedRows: string[]; disabled: boolean; widths: Record<string, number>; frozen: number;
  onSelection: (cell: CellSelection | null, rows: string[], count: number) => void;
  onEdit: (row: SheetRow, column: Column, input: string) => void;
  onPaste: (start: Item, values: readonly (readonly string[])[]) => void;
  onOverlay: (active: boolean) => void; onResize: (id: string, width: number) => void;
  onMove: (from: number, to: number) => void; onSort: (columnId: string) => void;
}

export default function SheetGrid(props: SheetGridProps) {
  const latest = useRef(props); latest.current = props;
  const editorRef = useRef<DataEditorRef>(null);
  const clickCount = useRef(0);
  const activated = useRef<Item | null>(null);
  const range = useRef<{ value: GridSelection; signature: string } | null>(null);
  const report = useCallback((active: boolean) => latest.current.onOverlay(active), []);
  const provideEditor = useMemo(() => {
    const Editor: ProvideEditorComponent<GridCell> = editor => <SheetCellOverlay {...editor} column={latest.current.columns.find(column => column.id === latest.current.selected?.columnId) ?? latest.current.columns[activated.current?.[0] ?? -1]} report={report} />;
    return (cell: GridCell) => cell.kind === GridCellKind.Text && !cell.readonly ? { editor: Editor } : undefined;
  }, [report]);
  const columns = useMemo(() => props.columns.map(column => ({ id: column.id, title: column.label, width: props.widths[column.id] ?? (column.kind === 'text' ? 220 : 150) })), [props.columns, props.widths]);
  const selection = useMemo<GridSelection>(() => {
    const row = props.rows.findIndex(row => row.row_id === props.selected?.rowId); const column = props.columns.findIndex(column => column.id === props.selected?.columnId);
    let rows = CompactSelection.empty(); props.rows.forEach((item, index) => { if (props.selectedRows.includes(item.row_id)) rows = rows.add(index); });
    const signature = JSON.stringify([props.rows.map(row => row.row_id), props.columns.map(column => column.id)]);
    const existing = range.current?.signature === signature ? range.current.value.current : undefined;
    return { columns: CompactSelection.empty(), rows, ...(row >= 0 && column >= 0 ? { current: existing && existing.cell[0] === column && existing.cell[1] === row ? existing : { cell: [column, row] as Item, range: { x: column, y: row, width: 1, height: 1 }, rangeStack: [] } } : {}) };
  }, [props.rows, props.columns, props.selected, props.selectedRows]);
  const getCellContent = useCallback(([x, y]: Item): GridCell => {
    const { rows, columns, drafts, route, disabled } = latest.current; const row = rows[y]; const column = columns[x];
    if (!row || !column) return { kind: GridCellKind.Loading, allowOverlay: false };
    const draft = drafts[cellKey(row.row_id, column.id)]; const value = draft ? draft.error ? draft.input : draft.value : row.values[column.id];
    const error = draft?.error ?? row.errors[column.id]?.message; const editable = column.editable && column.kind !== 'formula' && !disabled && row.status !== 'archived';
    const themeOverride = error ? { bgCell: '#fff0ee', textDark: '#a33525' } : draft ? { bgCell: '#fff8df' } : undefined;
    if (column.kind === 'asset_ref' && typeof value === 'string' && !draft) return { kind: GridCellKind.Image, data: [mediaContentUrl(route, value)], allowOverlay: false, readonly: true, themeOverride, copyData: value };
    return { kind: GridCellKind.Text, data: draft ? draft.input ?? '' : scalarText(value), displayData: error ? t('오류: {error}', { error }) : displayScalar(value), allowOverlay: editable, readonly: !editable, allowWrapping: column.kind === 'text', contentAlign: ['integer', 'decimal', 'formula'].includes(column.kind) ? 'right' : 'left', themeOverride, copyData: value == null ? '' : String(value) };
  }, []);
  return <div className="sheet-grid" data-testid="sheet-grid" aria-label={t('데이터 시트 그리드')} onMouseDownCapture={event => { clickCount.current = event.detail; }} onKeyDownCapture={event => {
    if (isComposing(event.nativeEvent) && event.key === 'Enter') event.stopPropagation();
  }}>
    <DataEditor ref={editorRef} columns={columns} rows={props.rows.length} getCellContent={getCellContent} width="100%" height={props.height ?? 420} rowMarkers="both" rowSelectionMode="multi" cellActivationBehavior="double-click"
      smoothScrollX smoothScrollY getCellsForSelection={true} gridSelection={selection} rangeSelect="rect" freezeColumns={Math.min(props.frozen, columns.length)}
      provideEditor={provideEditor} onCellActivated={cell => { activated.current = cell; }}
      onCellClicked={(cell, event) => {
        activated.current = cell; editorRef.current?.focus();
        // Glide counts recent mouseups outside the grid as double clicks too.
        // Use the browser's click count so returning from a toolbar or details
        // panel keeps a single click available for range selection and paste.
        if (!event.isTouch && event.isDoubleClick && clickCount.current < 2) event.preventDefault();
      }}
      onGridSelectionChange={value => {
        const p = latest.current; const [x, y] = value.current?.cell ?? [-1, -1];
        range.current = { value, signature: JSON.stringify([p.rows.map(row => row.row_id), p.columns.map(column => column.id)]) };
        const cell = p.rows[y] && p.columns[x] ? { rowId: p.rows[y].row_id, columnId: p.columns[x].id } : null;
        const rows = value.rows.toArray().flatMap(index => p.rows[index] ? [p.rows[index].row_id] : []);
        const count = value.current ? value.current.range.width * value.current.range.height : 0;
        p.onSelection(cell, rows, count);
      }}
      onCellEdited={([x, y], value) => {
        const p = latest.current; if (p.disabled || !p.rows[y] || !p.columns[x] || p.rows[y].status === 'archived') return;
        if (value.kind === GridCellKind.Text) p.onEdit(p.rows[y], p.columns[x], value.data);
      }}
      onPaste={(start, values) => { if (!latest.current.disabled) latest.current.onPaste(start, values); return false; }}
      onDelete={() => false} onColumnResize={(column, width) => { if (column.id) latest.current.onResize(column.id, width); }}
      onColumnResizeEnd={(column, width) => { if (column.id) latest.current.onResize(column.id, width); }}
      onColumnMoved={(from, to) => latest.current.onMove(from, to)} onHeaderClicked={index => { const column = latest.current.columns[index]; if (column) latest.current.onSort(column.id); }} />
  </div>;
}
