import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { getDefaultTheme, GridCellKind, imageCellRenderer, type DataEditorProps, type DataEditorRef, type DrawArgs, type ImageCell } from '@glideapps/glide-data-grid';
import SheetGrid, { type SheetGridProps } from './SheetGrid';
import { cellKey, type Column, type SheetRow } from './sheet';

// Capture the real component's boundary; keep the real Glide renderer/exports.
const editor = vi.hoisted(() => ({ latest: null as DataEditorProps | null }));
vi.mock('@glideapps/glide-data-grid', async importOriginal => {
  const actual = await importOriginal<typeof import('@glideapps/glide-data-grid')>();
  const { forwardRef } = await import('react');
  return { ...actual, default: forwardRef<DataEditorRef, DataEditorProps>((props, _ref) => { editor.latest = props; return null; }) };
});

const asset = 'asset_first';
const image: Column = { id: 'col_image', kind: 'asset_ref', label: '참고 이미지', description: '', editable: true, nullable: true, constraints: {} };
const original: SheetRow = { row_id: 'row_first', status: 'draft', digest: 'a'.repeat(64), values: { col_image: asset }, errors: {} };
let container: HTMLDivElement;
let root: Root;
let props: SheetGridProps;

beforeEach(() => {
  editor.latest = null;
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  container = document.createElement('div'); document.body.append(container); root = createRoot(container);
  props = {
    route: { projectId: 'proj_first', sheetId: 'sheet_first', rowId: null, columnId: null },
    columns: [image], rows: [original], drafts: {}, selected: null, selectedRows: [], disabled: false, widths: {}, frozen: 0,
    onSelection: vi.fn(), onEdit: vi.fn(), onPaste: vi.fn(), onOverlay: vi.fn(), onResize: vi.fn(), onMove: vi.fn(), onSort: vi.fn(),
  };
});
afterEach(async () => { await act(async () => root.unmount()); container.remove(); vi.unstubAllGlobals(); });
async function render() { await act(async () => root.render(createElement(SheetGrid, props))); }
function cell() {
  if (!editor.latest) throw new Error('The actual SheetGrid must supply DataEditor props');
  return editor.latest.getCellContent([0, 0]);
}

function loadedUrl(value: ImageCell) {
  const loadOrGetImage = vi.fn((_url: string, _column: number, _row: number) => undefined);
  const theme = getDefaultTheme();
  // No decoded bitmap is returned, so the real renderer requests its URL but
  // does not use a canvas context or sprites in this focused unit boundary.
  const args: DrawArgs<ImageCell> = {
    cell: value, col: 0, row: 0, rect: { x: 0, y: 0, width: 150, height: 34 },
    theme: { ...theme, headerFontFull: `${theme.headerFontStyle} ${theme.fontFamily}`,
      baseFontFull: `${theme.baseFontStyle} ${theme.fontFamily}`, markerFontFull: `${theme.markerFontStyle} ${theme.fontFamily}` },
    ctx: {} as CanvasRenderingContext2D,
    spriteManager: {} as DrawArgs<ImageCell>['spriteManager'],
    imageLoader: { loadOrGetImage, setWindow: vi.fn(), setCallback: vi.fn() },
    highlighted: false, hoverAmount: 0, hoverX: undefined, hoverY: undefined,
    cellFillColor: theme.bgCell, hyperWrapping: false, requestAnimationFrame: vi.fn(),
    drawState: [undefined, vi.fn()], frameTime: 0, overrideCursor: undefined,
  };
  imageCellRenderer.draw(args, value);
  return loadOrGetImage;
}

describe('sheet image content URL passed to the actual Glide renderer', () => {
  it('loads the scoped content URL while copying the asset ID', async () => {
    await render();
    const value = cell();
    if (value.kind !== GridCellKind.Image) throw new Error('An original asset reference must produce an image cell');
    const expected = `/api/v1/projects/proj_first/assets/${asset}/content`;
    expect(value.data).toEqual([expected]);
    expect(value.copyData).toBe(asset); expect(value.readonly).toBe(true); expect(value.allowOverlay).toBe(false);
    const loader = loadedUrl(value);
    expect(loader).toHaveBeenCalledExactlyOnceWith(expected, 0, 0);
    expect(loader).not.toHaveBeenCalledWith(asset, expect.anything(), expect.anything());
    const url = new URL(loader.mock.calls[0][0], 'http://127.0.0.1:5173');
    expect(url.pathname).toBe(`/api/v1/projects/proj_first/assets/${asset}/content`);
    expect([...url.searchParams]).toEqual([]); expect(url.username).toBe(''); expect(url.password).toBe('');
    expect(url.hash).toBe('');
  });

  it('preserves the image error theme and fixed copy identity without changing the original row', async () => {
    const row: SheetRow = { ...original, errors: { col_image: { code: 'reference', message: '원래 오류 표시' } } };
    props = { ...props, rows: [row], disabled: true };
    const before = structuredClone(row);
    await render();
    const value = cell();
    if (value.kind !== GridCellKind.Image) throw new Error('An unchanged original asset must remain an image cell');
    expect(value.themeOverride).toEqual({ bgCell: '#fff0ee', textDark: '#a33525' });
    expect(value.copyData).toBe(asset); expect(value.readonly).toBe(true); expect(value.allowOverlay).toBe(false);
    expect(loadedUrl(value)).toHaveBeenCalledExactlyOnceWith(`/api/v1/projects/proj_first/assets/${asset}/content`, 0, 0);
    expect(row).toEqual(before);
  });

  it.each(['null', 'text', 'draft'] as const)('keeps a %s value on the existing text-cell path', async kind => {
    if (kind === 'null') props = { ...props, rows: [{ ...original, values: { col_image: null } }] };
    else if (kind === 'text') props = { ...props, columns: [{ ...image, kind: 'text' }] };
    else props = { ...props, drafts: { [cellKey(original.row_id, image.id)]: {
      rowId: original.row_id, columnId: image.id, input: 'asset_draft', value: 'asset_draft', expectedRowDigest: original.digest, error: null,
    } } };
    await render();
    const value = cell();
    if (value.kind !== GridCellKind.Text) throw new Error('Null, plain text and unsaved drafts must not load images');
    expect(value.data).toBe(kind === 'null' ? '' : kind === 'draft' ? 'asset_draft' : asset);
    expect(value.displayData).toBe(kind === 'null' ? '값 없음' : kind === 'draft' ? 'asset_draft' : asset);
    expect(value.allowOverlay).toBe(true); expect(value.readonly).toBe(false);
    expect(original.values.col_image).toBe(asset);
  });
});
