import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import SheetWorkspace from './SheetWorkspace';
import { workspaceStatusChangedEvent } from './workspaceEvents';
import type { SheetGridProps } from './SheetGrid';
const grid = vi.hoisted(() => ({ latest: null as SheetGridProps | null }));
// Grid callback double: these tests cover the workspace refresh, not canvas painting.
vi.mock('./SheetGrid', () => ({ default: (props: SheetGridProps) => { grid.latest = props; return null; } }));
vi.mock('./ProjectNavigator', () => ({ default: () => null }));

const scope = { projectId: 'proj_' + '1'.repeat(32) }; const route = { ...scope, sheetId: 'sheet_one', rowId: null, columnId: null }; const digest = 'a'.repeat(64);
const schema = { format_version: 1, id: 'sheet_one', title: '몬스터', module: 'general', status: 'draft', description: '', tags: [], aliases: [], related_ids: [], columns: [{ id: 'col_hp', label: '체력', kind: 'integer', editable: true, nullable: false, description: '', constraints: {} }] };
const state = { saved: true, committed: false, synced: false, pending_count: 0, recovery_required: false, reconciliation_required: false };
let hp = 100; let manifest = digest;
function query() { return { sheet_id: 'sheet_one', schema_digest: digest, query_digest: digest, manifest_digest: manifest, generation: 1, rows: [{ row_id: 'row_one', digest: manifest, status: 'active', values: { col_hp: hp }, errors: {} }], columns: ['col_hp'], limit: 100, matched_count: 1, total_count: 1, archived_count: 0, next_cursor: null }; }
const response = (value: unknown) => new Response(JSON.stringify(value), { status: 200 });
let container: HTMLDivElement; let root: Root;
beforeEach(() => { hp = 100; manifest = digest; grid.latest = null; vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true); container = document.createElement('div'); document.body.append(container); root = createRoot(container); });
afterEach(async () => { await act(async () => root.unmount()); container.remove(); vi.useRealTimers(); vi.unstubAllGlobals(); });
function fetcher() {
  const mock = vi.fn(async (url: string) => {
    if (url.includes('/local-session')) return response({ token: 'sheet-live-session' });
    if (/\/schema(?:\?|$)/.test(url)) return response({ schema, digest });
    if (/\/query(?:\?|$)/.test(url)) return response(query());
    if (/\/resources(?:\?|$)/.test(url)) return response({ items: [], total: 0, digest, limit: 1000, offset: 0 });
    if (/\/views(?:\?|$)/.test(url)) return response({ items: [], total: 0, digest });
    if (/\/git\/status(?:\?|$)/.test(url)) return response(state);
    return response({ id: scope.projectId, name: '원본 테스트' });
  }); vi.stubGlobal('fetch', mock); return mock;
}
const queries = (mock: ReturnType<typeof fetcher>) => mock.mock.calls.filter(([url]) => /\/query(?:\?|$)/.test(String(url))).length;
function field(label: string) { return container.querySelector<HTMLInputElement | HTMLTextAreaElement>(`[aria-label="${label}"]`)!; }
async function input(label: string, value: string) { await act(async () => { const item = field(label); Object.getOwnPropertyDescriptor(item instanceof HTMLInputElement ? HTMLInputElement.prototype : HTMLTextAreaElement.prototype, 'value')!.set!.call(item, value); item.dispatchEvent(new Event('input', { bubbles: true })); }); }
async function render() { await act(async () => root.render(createElement(SheetWorkspace, { route, navigate: vi.fn() }))); }
const wait = (ms: number) => act(async () => { await new Promise(resolve => setTimeout(resolve, ms)); });
async function emit(type = 'resource.saved', target: { projectId: string } = scope) {
  await act(async () => { window.dispatchEvent(new CustomEvent(workspaceStatusChangedEvent, { detail: { scope: target, event: { type } } })); });
  await wait(450);
}
const banner = () => [...container.querySelectorAll('.doc-warning')].find(item => item.textContent?.includes('다른 곳(AI 연결·다른 창)에서 이 시트가 저장됐습니다'));
const shownHp = () => grid.latest?.rows[0]?.values.col_hp;

describe('sheet refresh after a save elsewhere (external MCP edit)', () => {
  it('re-reads the saved rows right away when nothing is being edited', async () => {
    const mock = fetcher(); await render(); expect(shownHp()).toBe(100);
    hp = 120; manifest = 'b'.repeat(64);
    const before = queries(mock);
    await emit('resource.saved', { ...scope, projectId: 'proj_other' }); expect(queries(mock)).toBe(before);
    await emit();
    expect(shownHp()).toBe(120); expect(field('셀 값').value).toBe('120'); expect(banner()).toBeUndefined();
  });
  it('makes no visible change when the save did not change this sheet', async () => {
    const mock = fetcher(); await render(); const before = queries(mock);
    await emit();
    expect(queries(mock)).toBe(before + 1); expect(shownHp()).toBe(100); expect(banner()).toBeUndefined();
  });
  it('keeps the input in progress, offers the latest original, and takes it after the input is cleared', async () => {
    fetcher(); await render();
    await input('TSV 붙여넣기', '사용자 붙여넣기 입력');
    hp = 130; manifest = 'c'.repeat(64);
    await emit();
    expect(banner()).toBeDefined(); expect(field('TSV 붙여넣기').value).toBe('사용자 붙여넣기 입력'); expect(shownHp()).toBe(100);
    await input('TSV 붙여넣기', '');
    await wait(450);
    expect(shownHp()).toBe(130); expect(banner()).toBeUndefined();
  });
  it('renders topbar history and reference buttons inline without a ⋯ menu toggle', async () => {
    fetcher(); await render();
    const topbar = container.querySelector('.doc-topbar')!;
    expect(topbar.querySelector('.doc-topbar-more')).toBeNull();
    expect(topbar.querySelector('button[aria-label="작업 메뉴"]')).toBeNull();
    const tools = [...topbar.querySelectorAll('.doc-topbar-tools > button')].map(item => item.textContent);
    expect(tools).toEqual(['시트 Git 이력', '참조']);
  });
});
