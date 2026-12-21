import { webcrypto } from 'node:crypto';
import { detail as historyDetail, list as historyList, scope as historyScope, response as historyResponse } from './sheetHistory.testFixtures';
import { notifyHistoryReadDenied } from './historyReadAccess';
import { ApiError } from './apiError';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, createElement, Fragment } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import SheetWorkspace from './SheetWorkspace';
import { checkRowProposalWrite, notifyRowProposalSaved } from './rowProposalGuard';
import { checkSheetImportWrite, sheetImportOpenEvent } from './sheetImport';
import ProjectBackupTrigger from './ProjectBackupTrigger';
import { projectRestoreOpenEvent } from './projectBackup';
import type { SheetGridProps } from './SheetGrid';
const grid = vi.hoisted(() => ({ latest: null as SheetGridProps | null }));
// Exercise the actual workspace/inspector with a grid callback double. These
// tests do not prove real canvas painting, overlay input or media decoding.
vi.mock('./SheetGrid', () => ({ default: (props: SheetGridProps) => { grid.latest = props; return null; } }));
const scope = { projectId: 'proj_' + '1'.repeat(32) }; const route = { ...scope, sheetId: 'sheet_one', rowId: null, columnId: null }; const digest = 'a'.repeat(64);
const schema = { format_version: 1, id: 'sheet_one', title: '몬스터', module: 'general', status: 'draft', description: '', tags: [], aliases: [], related_ids: [], columns: [{ id: 'col_hp', label: '체력', kind: 'integer', editable: true, nullable: false, description: '', constraints: {} }] };
const state = { saved: true, committed: false, synced: false, pending_count: 0, recovery_required: false, reconciliation_required: false };
function query(value = 100, id = 'sheet_one') { return { sheet_id: id, schema_digest: digest, query_digest: digest, manifest_digest: digest, generation: 1, rows: [{ row_id: 'row_one', digest, status: 'active', values: { col_hp: value }, errors: {} }], columns: ['col_hp'], limit: 100, matched_count: 1, total_count: 1, archived_count: 0, next_cursor: null }; }
const response = (value: unknown) => new Response(JSON.stringify(value), { status: 200 });
let container: HTMLDivElement; let root: Root;
beforeEach(() => { grid.latest = null; vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true); container = document.createElement('div'); document.body.append(container); root = createRoot(container); });
afterEach(async () => { await act(async () => root.unmount()); container.remove(); vi.useRealTimers(); vi.unstubAllGlobals(); });
async function render(options: { sheetId?: string; embedded?: boolean; disabled?: boolean; proposalBlocked?: boolean; onStateChange?: (dirty: boolean, busy: boolean) => void } = {}) { await act(async () => root.render(createElement(SheetWorkspace, { route: { ...route, sheetId: options.sheetId ?? route.sheetId }, navigate: vi.fn(), ...options }))); }
function fetcher(handler?: (url: string, options: RequestInit) => Promise<Response> | null) {
  const mock = vi.fn(async (url: string, options: RequestInit) => {
    const special = handler?.(url, options); if (special) return special;
    if (url.includes('/local-session')) return response({ token: 'sheet-session' });
    if (/\/schema(?:\?|$)/.test(url)) { const id = /\/sheets\/([^/]+)\/schema/.exec(url)![1]; return response({ schema: { ...schema, id }, digest }); }
    if (/\/query(?:\?|$)/.test(url)) return response(query(100, /\/sheets\/([^/]+)\/query/.exec(url)![1]));
    if (/\/resources(?:\?|$)/.test(url)) return response({ items: [], total: 0, digest, limit: 1000, offset: 0 });
    if (/\/views(?:\?|$)/.test(url)) return response({ items: [], total: 0, digest });
    if (/\/git\/status(?:\?|$)/.test(url)) return response(state);
    return response({ id: scope.projectId, name: '원본 테스트' });
  }); vi.stubGlobal('fetch', mock); return mock;
}
function field(label: string) { return container.querySelector<HTMLInputElement | HTMLTextAreaElement>(`[aria-label="${label}"]`)!; }
async function input(label: string, value: string) { await act(async () => { const item = field(label); Object.getOwnPropertyDescriptor(item instanceof HTMLInputElement ? HTMLInputElement.prototype : HTMLTextAreaElement.prototype, 'value')!.set!.call(item, value); item.dispatchEvent(new Event('input', { bubbles: true })); }); }
function button(name: string) {
  const find = () => [...container.querySelectorAll<HTMLButtonElement>('button')].find(item => item.textContent === name || item.getAttribute('aria-label') === name);
  // Standalone sheet import/export live in the sheet ⋯ menu; open it when the item is not rendered yet.
  const menu = container.querySelector<HTMLButtonElement>('button[aria-label="시트 메뉴"][aria-expanded="false"]');
  if (!find() && menu) act(() => { menu.click(); });
  return find()!;
}
describe('sheet buffers and row proposal publication', () => {
  it('never reports an unsaved edit while an embedded sheet loads and selects cells', async () => {
    fetcher(url => /\/query(?:\?|$)/.test(url) ? Promise.resolve(response({ ...query(), matched_count: 2, total_count: 2, rows: [query(100).rows[0], { ...query(7).rows[0], row_id: 'row_two' }] })) : null);
    const reported = vi.fn(); await render({ embedded: true, onStateChange: reported });
    await act(async () => grid.latest!.onSelection({ rowId: 'row_one', columnId: 'col_hp' }, ['row_one'], 1));
    expect(field('셀 값').value).toBe('100');
    await act(async () => grid.latest!.onSelection({ rowId: 'row_two', columnId: 'col_hp' }, ['row_two'], 1));
    expect(field('셀 값').value).toBe('7');
    expect(reported).not.toHaveBeenCalledWith(true, expect.anything());
    await input('셀 값', '8'); expect(reported).toHaveBeenLastCalledWith(true, false); expect(field('셀 값').value).toBe('8');
  });

  it('opens restore beside the independent sheet workspace without losing inspector/IME/TSV or grid drafts', async () => { const mock = fetcher(); const opened = vi.fn(); window.addEventListener(projectRestoreOpenEvent, opened); try { await act(async () => root.render(createElement(Fragment, null, createElement(SheetWorkspace, { route, navigate: vi.fn() }), createElement(ProjectBackupTrigger, { scope })))); await input('셀 값', '777'); await input('TSV 붙여넣기', '001\t복원 옆 초안'); const editor = field('셀 값'); editor.focus(); const drafts = grid.latest!.drafts; await act(async () => editor.dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true }))); mock.mockClear(); const trigger = button('백업에서 복원'); const press = new MouseEvent('mousedown', { bubbles: true, cancelable: true }); trigger.dispatchEvent(press); expect(press.defaultPrevented).toBe(true); expect(trigger.classList.contains('click-outside-ignore')).toBe(true); await act(async () => trigger.click()); expect(opened).toHaveBeenCalledOnce(); expect(mock).not.toHaveBeenCalled(); expect(field('셀 값')).toBe(editor); expect(editor.value).toBe('777'); expect(field('TSV 붙여넣기').value).toBe('001\t복원 옆 초안'); expect(grid.latest!.drafts).toBe(drafts); expect(document.activeElement).toBe(editor); expect(checkSheetImportWrite(scope, null)).toBe(false); } finally { window.removeEventListener(projectRestoreOpenEvent, opened); } });

  it.each([false, true])('opens the common importer without replacing current dirty/IME/TSV buffers (embedded=%s)', async embedded => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
    const currentSchema = { ...schema, columns: [...schema.columns,
      { ...schema.columns[0], id: 'col_ref', label: '연결 문서', kind: 'ref', nullable: true, constraints: { ref_kind: 'doc' } },
      { ...schema.columns[0], id: 'col_asset', label: '연결 미디어', kind: 'asset_ref', nullable: true }] };
    const resources = [
      { id: 'doc_choice', kind: 'doc', title: '원래 문서 선택지' },
      { id: 'asset_choice', kind: 'asset', title: '원래 미디어 선택지' },
      { id: 'sheet_one', kind: 'sheet', title: '몬스터' },
    ].map(item => ({ ...item, module: 'general', status: 'draft', path: item.id,
      digest, aliases: [], related_ids: [], summary: '', tags: [] }));
    const base = `/api/v1/projects/${scope.projectId}`;
    const urls = { project: `${base}`, all: `${base}/resources?limit=1000`,
      catalog: `${base}/resources?kind=sheet&limit=1000`,
      schema: `${base}/sheets/sheet_one/schema`,
      query: `${base}/sheets/sheet_one/query`, status: `${base}/git/status` };
    const mock = fetcher(url => {
      if (url === urls.schema) return Promise.resolve(response({ schema: currentSchema, digest }));
      if (url === urls.query) {
        const current = query();
        return Promise.resolve(response({ ...current, columns: currentSchema.columns.map(column => column.id),
          rows: current.rows.map(row => ({ ...row, values: { ...row.values, col_ref: null, col_asset: null } })) }));
      }
      if (url === urls.all || url === urls.catalog) {
        const items = url === urls.all ? resources : resources.filter(item => item.kind === 'sheet');
        return Promise.resolve(response({ items, total: items.length, digest, limit: 1000, offset: 0 }));
      }
      return null;
    });
    const assertReads = (initial: boolean) => {
      for (const [name, url] of Object.entries(urls)) {
        const calls = mock.mock.calls.filter(([observed]) => observed === url);
        const count = name === 'catalog' ? Number(!embedded) : name === 'project' || name === 'all' ? Number(initial) : 1;
        expect(calls, name).toHaveLength(count);
        expect(calls.every(([, options]) => options.method === (name === 'query' ? 'POST' : 'GET')), name).toBe(true);
      }
      const request = mock.mock.calls.find(([url]) => url === urls.query)!;
      expect(JSON.parse(String(request[1].body))).toMatchObject({ expected_schema_digest: digest, limit: 100 });
    };
    const assertChoices = async () => {
      for (const [columnId, id, title] of [
        ['col_ref', 'doc_choice', '원래 문서 선택지'], ['col_asset', 'asset_choice', '원래 미디어 선택지'],
      ]) {
        await act(async () => grid.latest!.onSelection({ rowId: 'row_one', columnId }, ['row_one'], 1));
        const selector = container.querySelector<HTMLSelectElement>('select[aria-label="셀 값"]')!;
        expect([...selector.options].filter(option => option.value).map(option => [option.value, option.textContent])).toEqual([[id, title]]);
      }
      await act(async () => grid.latest!.onSelection({ rowId: 'row_one', columnId: 'col_hp' }, ['row_one'], 1));
      expect(field('셀 값').value).toBe('100');
    };
    const opened = vi.fn(); window.addEventListener(sheetImportOpenEvent, opened);
    const reported = vi.fn();
    try {
      await render({ embedded, onStateChange: reported }); assertReads(true); await assertChoices();
      mock.mockClear();
      await act(async () => button(embedded ? '시트 내용 새로고침' : '목록과 상태 새로고침').click());
      assertReads(false); await assertChoices();
      await act(async () => grid.latest!.onEdit(grid.latest!.rows[0], grid.latest!.columns[0], '456'));
      const originalDrafts = grid.latest!.drafts;
      const overflow = [['901', 'doc_choice', 'asset_choice'], ['902', 'doc_choice', 'asset_choice']];
      const raw = overflow.map(row => row.join('\t')).join('\n');
      mock.mockClear();
      await act(async () => grid.latest!.onPaste([0, 0], overflow));
      const plan = container.querySelector('[aria-label="초과 붙여넣기 계획"]')!;
      expect(plan).not.toBeNull();
      expect(plan.textContent).toContain('row_one'); expect(plan.textContent).toContain('902');
      const nativePlan = plan.textContent;
      expect(field('TSV 붙여넣기').value).toBe(raw);
      expect(grid.latest!.drafts).toBe(originalDrafts); expect(button('실행 취소').disabled).toBe(false);
      expect(mock).not.toHaveBeenCalled(); expect(reported).toHaveBeenLastCalledWith(true, false);
      await act(async () => container.querySelector<HTMLButtonElement>('[aria-label="초과 붙여넣기 계획 닫기"]')!.click());
      expect(container.querySelector('[aria-label="초과 붙여넣기 계획"]')).toBeNull();
      expect(field('TSV 붙여넣기').value).toBe(raw); expect(grid.latest!.drafts).toBe(originalDrafts);
      expect(reported).toHaveBeenLastCalledWith(true, false);
      await act(async () => button('범위 적용').click());
      expect(container.querySelector('[aria-label="초과 붙여넣기 계획"]')!.textContent).toBe(nativePlan);
      await input('TSV 붙여넣기', raw.replace('902', '마지막 잘못된 정수'));
      await act(async () => button('범위 적용').click());
      expect(container.querySelector('[aria-label="초과 붙여넣기 계획"]')!.textContent).toContain('정수를 입력');
      expect(field('TSV 붙여넣기').value).toBe(raw.replace('902', '마지막 잘못된 정수'));
      expect(grid.latest!.drafts).toBe(originalDrafts); expect(mock).not.toHaveBeenCalled();
      await input('셀 값', '777'); await input('TSV 붙여넣기', '001\t입력 보존'); const editor = field('셀 값'); editor.focus(); const before = grid.latest!.drafts; await act(async () => editor.dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true }))); mock.mockClear(); const trigger = button('이 시트로 가져오기'); const press = new MouseEvent('mousedown', { bubbles: true, cancelable: true }); trigger.dispatchEvent(press); expect(press.defaultPrevented).toBe(true); await act(async () => trigger.click()); expect(opened).toHaveBeenCalledOnce(); expect((opened.mock.calls[0][0] as CustomEvent).detail).toMatchObject({ ...scope, sheetId: 'sheet_one' }); expect(mock).not.toHaveBeenCalled(); expect(field('셀 값')).toBe(editor); expect(editor.value).toBe('777'); expect(field('TSV 붙여넣기').value).toBe('001\t입력 보존'); expect(grid.latest!.drafts).toBe(before); expect(document.activeElement).toBe(editor); await act(async () => expect(checkSheetImportWrite(scope, null)).toBe(false));
    }
    finally { window.removeEventListener(sheetImportOpenEvent, opened); }
  });
  it('blocks new-sheet import during an unresolved original save and preserves the exact existing save ticket', async () => {
    vi.stubGlobal('crypto', webcrypto); const keys: string[] = []; fetcher((url, options) => { if (!/\/cells(?:\?|$)/.test(url)) return null; keys.push(new Headers(options.headers).get('Idempotency-Key')!); return Promise.reject(new Error('lost original ACK')); }); await render(); await act(async () => grid.latest!.onEdit(grid.latest!.rows[0], grid.latest!.columns[0], '777')); await act(async () => button('변경 저장').click()); const before = grid.latest!.drafts; const importButton = button('이 시트로 가져오기'); await act(async () => { importButton.click(); expect(checkSheetImportWrite(scope, null)).toBe(false); }); expect(grid.latest!.drafts).toBe(before); await act(async () => button('같은 변경 다시 저장').click()); expect(keys).toHaveLength(2); expect(keys[1]).toBe(keys[0]);
  });
  it('blocks new-sheet import for unchanged IME and removes its project guard after unmount', async () => { fetcher(); await render(); expect(checkSheetImportWrite(scope, null)).toBe(true); await act(async () => { field('셀 값').dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true })); expect(checkSheetImportWrite(scope, null)).toBe(false); }); await act(async () => root.render(null)); expect(checkSheetImportWrite(scope, null)).toBe(true); });
  it.each([false, true])('opens saved-sheet export without querying or replacing dirty/IME/TSV inputs (embedded=%s)', async embedded => {
    const mock = fetcher(); await render({ embedded }); await input('셀 값', '777'); await input('TSV 붙여넣기', '001\t원문 유지'); const editor = field('셀 값'); editor.focus(); const before = grid.latest!.drafts;
    await act(async () => editor.dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true }))); mock.mockClear(); const opener = button('시트 내보내기'); const press = new MouseEvent('mousedown', { bubbles: true, cancelable: true }); opener.dispatchEvent(press); expect(press.defaultPrevented).toBe(true);
    await act(async () => opener.click()); expect(document.querySelector('[aria-label="저장된 시트 내보내기"]')).not.toBeNull(); expect(mock).not.toHaveBeenCalled(); expect(field('셀 값')).toBe(editor); expect(editor.value).toBe('777'); expect(field('TSV 붙여넣기').value).toBe('001\t원문 유지'); expect(grid.latest!.drafts).toBe(before); expect(document.activeElement).toBe(editor);
    await act(async () => document.querySelector<HTMLButtonElement>('[aria-label="시트 내보내기 닫기"]')!.click()); expect(document.querySelector('[aria-label="저장된 시트 내보내기"]')).toBeNull(); expect(editor.value).toBe('777'); expect(checkRowProposalWrite(scope, 'sheet_one')).toBe(false); await act(async () => editor.dispatchEvent(new CompositionEvent('compositionend', { bubbles: true })));
  });
  it('retains the exact unknown save ticket and undo state across opening and closing export', async () => {
    vi.stubGlobal('crypto', webcrypto); const keys: string[] = []; const mock = fetcher((url, options) => { if (!/\/cells(?:\?|$)/.test(url)) return null; keys.push(new Headers(options.headers).get('Idempotency-Key')!); return Promise.reject(new Error('lost cells response')); }); await render();
    await act(async () => grid.latest!.onEdit(grid.latest!.rows[0], grid.latest!.columns[0], '777')); await act(async () => button('변경 저장').click()); expect(button('같은 변경 다시 저장')).toBeDefined(); const before = grid.latest!.drafts; const calls = mock.mock.calls.length;
    await act(async () => grid.latest!.onPaste([0, 0], [['901'], ['902']]));
    expect(container.querySelector('[aria-label="초과 붙여넣기 계획"]')).toBeNull();
    expect(field('TSV 붙여넣기').value).toBe(''); expect(grid.latest!.drafts).toBe(before);
    expect(mock.mock.calls.length).toBe(calls);
    { const exportButton = button('시트 내보내기'); await act(async () => exportButton.click()); } await act(async () => document.querySelector<HTMLButtonElement>('[aria-label="시트 내보내기 닫기"]')!.click()); expect(mock.mock.calls.length).toBe(calls); expect(grid.latest!.drafts).toBe(before); expect(button('실행 취소').disabled).toBe(true); await act(async () => button('같은 변경 다시 저장').click()); expect(keys).toHaveLength(2); expect(keys[1]).toBe(keys[0]);
  });
  it('closes export on a matching read denial and preserves the parent-controlled buffer', async () => { fetcher(); await render({ embedded: true }); await input('TSV 붙여넣기', '부모 문서와 입력 유지'); { const exportButton = button('시트 내보내기'); await act(async () => exportButton.click()); } await act(async () => notifyHistoryReadDenied(scope, new ApiError('private authority', 403))); expect(document.querySelector('[aria-label="저장된 시트 내보내기"]')).toBeNull(); expect(field('TSV 붙여넣기').value).toBe('부모 문서와 입력 유지'); });
  it('closes an old export owner on a same-project sheet switch without querying export', async () => { const mock = fetcher(); await render(); await act(async () => grid.latest!.onPaste([0, 0], [['901'], ['902']])); expect(container.querySelector('[aria-label="초과 붙여넣기 계획"]')).not.toBeNull(); { const exportButton = button('시트 내보내기'); await act(async () => exportButton.click()); } await render({ sheetId: 'sheet_other' }); expect(document.querySelector('[aria-label="저장된 시트 내보내기"]')).toBeNull(); expect(container.querySelector('[aria-label="초과 붙여넣기 계획"]')).toBeNull(); expect(field('TSV 붙여넣기').value).toBe(''); expect(mock.mock.calls.some(([url]) => /\/export(?:\?|$)/.test(url))).toBe(false); });
  it.each(['inspector', 'TSV', 'overlay', 'view form', 'row form'] as const)('protects the latest %s state on this sheet while allowing unrelated sheets', async kind => {
    const currentSchema = { ...schema, columns: [...schema.columns, { ...schema.columns[0], id: 'col_mp', label: '마력' }] };
    let refreshed = false;
    const mock = fetcher(url => {
      if (kind !== 'TSV') return null;
      if (/\/schema(?:\?|$)/.test(url)) return Promise.resolve(response({ schema: currentSchema, digest }));
      if (/\/query(?:\?|$)/.test(url)) {
        const current = query(refreshed ? 110 : 100);
        return Promise.resolve(response({ ...current, generation: refreshed ? 2 : 1,
          query_digest: refreshed ? 'b'.repeat(64) : digest,
          rows: current.rows.map(row => ({ ...row, digest: refreshed ? 'b'.repeat(64) : digest,
            values: { ...row.values, col_mp: 200 } })), columns: ['col_hp', 'col_mp'] }));
      }
      return null;
    });
    await render(); expect(checkRowProposalWrite(scope, 'sheet_one')).toBe(true);
    if (kind === 'inspector') await input('셀 값', '777');
    else if (kind === 'TSV') { await input('TSV 붙여넣기', '901\t801\n902\t802'); await act(async () => button('범위 적용').click()); expect(container.querySelector('[aria-label="초과 붙여넣기 계획"]')).not.toBeNull(); }
    else if (kind === 'overlay') await act(async () => { grid.latest!.onOverlay(true); });
    else if (kind === 'view form') await input('보기 제목', '새 보기 초안');
    else await act(async () => button('행 추가').click());
    await act(async () => { expect(checkRowProposalWrite(scope, 'sheet_one')).toBe(false); expect(checkRowProposalWrite(scope, 'sheet_other')).toBe(true); }); expect(container.textContent).toContain('변경안과 입력은 유지');
    if (kind === 'TSV') {
      const raw = field('TSV 붙여넣기').value; const drafts = grid.latest!.drafts;
      await act(async () => container.querySelector<HTMLButtonElement>('[aria-label="초과 붙여넣기 계획 닫기"]')!.click());
      expect(field('TSV 붙여넣기').value).toBe(raw); expect(grid.latest!.drafts).toBe(drafts);
      await act(async () => { expect(checkRowProposalWrite(scope, 'sheet_one')).toBe(false); });
      await act(async () => button('범위 적용').click()); mock.mockClear();
      await act(async () => grid.latest!.onMove(0, 1));
      expect(grid.latest!.columns.map(column => column.id)).toEqual(['col_mp', 'col_hp']);
      expect(container.querySelector('[aria-label="초과 붙여넣기 계획"]')!.textContent).toContain('이 계획은 더 이상 유효하지 않습니다');
      expect(container.querySelector('[aria-label="초과 붙여넣기 계획"]')!.textContent).toContain('901');
      expect(field('TSV 붙여넣기').value).toBe(raw); expect(mock).not.toHaveBeenCalled();
      await act(async () => grid.latest!.onPaste([0, 0], [['901', '801'], ['902', '802']]));
      expect(container.querySelector('[aria-label="초과 붙여넣기 계획"]')!.textContent).not.toContain('이 계획은 더 이상 유효하지 않습니다');
      refreshed = true; await act(async () => grid.latest!.onSort('col_hp'));
      expect(mock.mock.calls.filter(([url]) => /\/query(?:\?|$)/.test(url))).toHaveLength(1);
      expect(grid.latest!.rows[0].values.col_hp).toBe(110);
      expect(container.querySelector('[aria-label="초과 붙여넣기 계획"]')!.textContent).toContain('이 계획은 더 이상 유효하지 않습니다');
      expect(field('TSV 붙여넣기').value).toBe(raw); expect(grid.latest!.drafts).toBe(drafts);
    }
  });
  it('protects composition even with an unchanged value and stops guarding after unmount', async () => {
    const mock = fetcher(); await render(); const drafts = grid.latest!.drafts; mock.mockClear();
    await act(async () => { field('셀 값').dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true })); expect(checkRowProposalWrite(scope, 'sheet_one')).toBe(false); grid.latest!.onPaste([0, 0], [['901'], ['902']]); });
    expect(container.querySelector('[aria-label="초과 붙여넣기 계획"]')).toBeNull(); expect(field('TSV 붙여넣기').value).toBe(''); expect(grid.latest!.drafts).toBe(drafts); expect(mock).not.toHaveBeenCalled();
    await act(async () => { field('셀 값').dispatchEvent(new CompositionEvent('compositionend', { bubbles: true })); expect(checkRowProposalWrite(scope, 'sheet_one')).toBe(true); });
  });
  it('separates the parent structural guard from another embedded sheet that disables direct editing', async () => {
    const mock = fetcher(); await render({ embedded: true, disabled: true, proposalBlocked: false }); expect(checkRowProposalWrite(scope, 'sheet_one')).toBe(true); const drafts = grid.latest!.drafts; mock.mockClear(); await act(async () => grid.latest!.onPaste([0, 0], [['901'], ['902']])); expect(container.querySelector('[aria-label="초과 붙여넣기 계획"]')).toBeNull(); expect(field('TSV 붙여넣기').value).toBe(''); expect(grid.latest!.drafts).toBe(drafts); expect(mock).not.toHaveBeenCalled(); await render({ embedded: true, disabled: true, proposalBlocked: true }); await act(async () => { expect(checkRowProposalWrite(scope, 'sheet_one')).toBe(false); });
  });
  it('gathers refreshed server state before publishing and preserves input entered during the response', async () => {
    let waiting = false; let deliver: ((value: Response) => void) | undefined; const mock = fetcher(url => waiting && /\/query(?:\?|$)/.test(url) ? new Promise<Response>(resolve => { deliver = resolve; }) : null); await render(); waiting = true;
    await act(async () => { notifyRowProposalSaved(scope, 'sheet_one', 'op_saved'); }); expect(deliver).toBeDefined(); await input('셀 값', '777'); await act(async () => { deliver!(response(query(120))); }); expect(field('셀 값').value).toBe('777'); expect(container.querySelector('[aria-label="현재 시트 데이터"]')!.textContent).toContain('100'); expect(container.textContent).toContain('편집 중인 입력은 유지'); expect(mock.mock.calls.some(([url]) => /\/query(?:\?|$)/.test(url))).toBe(true);
  });
  it('refreshes a clean same-sheet instance from the actual saved cells without notifying another sheet', async () => {
    let saved = false; const mock = fetcher(url => saved && /\/query(?:\?|$)/.test(url) ? Promise.resolve(response(query(120))) : null); await render(); mock.mockClear(); await act(async () => { notifyRowProposalSaved(scope, 'sheet_other', 'op_other'); }); expect(mock).not.toHaveBeenCalled(); saved = true; await act(async () => { notifyRowProposalSaved(scope, 'sheet_one', 'op_saved'); }); expect(field('셀 값').value).toBe('120'); expect(container.textContent).toContain('저장 원문과 Git 상태를 확인');
  });
  it('drops a late saved response after the current fixed sheet identity changed', async () => {
    let waiting = false; let deliver: ((value: Response) => void) | undefined; fetcher(url => waiting && /\/sheets\/sheet_one\/query(?:\?|$)/.test(url) ? new Promise<Response>(resolve => { deliver = resolve; }) : null); await render(); waiting = true; await act(async () => { notifyRowProposalSaved(scope, 'sheet_one', 'op_saved'); }); await render({ sheetId: 'sheet_other' }); await act(async () => { deliver!(response(query(120))); }); expect(field('셀 값').value).toBe('100'); expect(container.querySelector('h1')!.textContent).toBe('몬스터'); expect(checkRowProposalWrite(scope, 'sheet_one')).toBe(true); expect(checkRowProposalWrite(scope, 'sheet_other')).toBe(true);
  });
  it('opens source-sheet history without replacing current cell, TSV, drafts or undo guards', async () => { vi.stubGlobal('crypto', webcrypto); const mock = fetcher(url => url.includes('/history/') ? Promise.resolve(historyResponse(historyDetail())) : /\/history(?:\?|$)/.test(url) ? Promise.resolve(historyResponse(historyList())) : null); await render({ sheetId: historyScope.sheetId }); await input('셀 값', '777'); await input('TSV 붙여넣기', '001\t미정'); const before = grid.latest!.drafts; await act(async () => button('시트 Git 이력').click()); await act(async () => { await new Promise(resolve => setTimeout(resolve, 50)); }); expect(container.querySelector('[aria-label="시트 Git 이력"]')).not.toBeNull(); expect(field('셀 값').value).toBe('777'); expect(field('TSV 붙여넣기').value).toBe('001\t미정'); expect(grid.latest!.drafts).toEqual(before); expect(mock.mock.calls.filter(([url, options]) => url.includes('/history') && options.method !== 'GET')).toHaveLength(0); });
  it('does not open history during Korean composition or an active Glide overlay', async () => { vi.stubGlobal('crypto', webcrypto); const mock = fetcher(); await render(); await act(async () => field('셀 값').dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true }))); await act(async () => button('시트 Git 이력').click()); expect(container.querySelector('[aria-label="시트 Git 이력"]')).toBeNull(); await act(async () => field('셀 값').dispatchEvent(new CompositionEvent('compositionend', { bubbles: true }))); await act(async () => grid.latest!.onOverlay(true)); expect(button('시트 Git 이력').disabled).toBe(true); expect(mock.mock.calls.filter(([url]) => url.includes('/history'))).toHaveLength(0); });
  it.each([403, 404].flatMap(status => [false, true].map(embedded => ({ status, embedded }))))('current sheet status $status closes history while preserving the cell inspector and paste buffer (embedded=$embedded)', async ({ status, embedded }) => {
    vi.stubGlobal('crypto', webcrypto); vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] }); let denied = false;
    const mock = fetcher(url => /\/history(?:\?|$)/.test(url) ? Promise.resolve(historyResponse(historyList())) : denied && /\/git\/status(?:\?|$)/.test(url) ? Promise.resolve(historyResponse({ detail: { message: '현재 읽기 권한 없음' } }, status)) : null);
    await render({ sheetId: historyScope.sheetId, embedded });
    await act(async () => grid.latest!.onPaste([0, 0], [['001'], ['002']]));
    expect(container.querySelector('[aria-label="초과 붙여넣기 계획"]')).not.toBeNull();
    await input('셀 값', '777'); const editor = field('셀 값'); const drafts = grid.latest!.drafts;
    await act(async () => button('시트 Git 이력').click()); await act(async () => { await new Promise(resolve => setTimeout(resolve, 50)); }); expect(container.querySelector('[aria-label="시트 Git 이력"]')).not.toBeNull();
    await act(async () => editor.dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true })));
    mock.mockClear(); denied = true; await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
    expect(mock.mock.calls.filter(([url]) => /\/git\/status(?:\?|$)/.test(url))).toHaveLength(1);
    expect(container.querySelector('[aria-label="시트 Git 이력"]')).toBeNull(); expect(field('셀 값')).toBe(editor); expect(editor.value).toBe('777'); expect(field('TSV 붙여넣기').value).toBe('001\n002');
    expect(container.querySelector('[aria-label="초과 붙여넣기 계획"]')).toBeNull(); expect(grid.latest!.drafts).toBe(drafts);
  });
  it('revokes embedded historical data only for the same project and storage; parent and sibling buffers remain mounted', async () => { vi.stubGlobal('crypto', webcrypto); fetcher(url => /\/history(?:\?|$)/.test(url) ? Promise.resolve(historyResponse(historyList())) : null); await render({ sheetId: historyScope.sheetId, embedded: true }); await input('TSV 붙여넣기', '부모 문서 원문 보존'); await act(async () => button('시트 Git 이력').click()); await act(async () => { await new Promise(resolve => setTimeout(resolve, 50)); }); await act(async () => notifyHistoryReadDenied({ ...scope, projectId: 'proj_other' }, new ApiError('다른 프로젝트', 404))); expect(container.querySelector('[aria-label="시트 Git 이력"]')).not.toBeNull(); await act(async () => notifyHistoryReadDenied(scope, new ApiError('부모 권한 회수', 404))); expect(container.querySelector('[aria-label="시트 Git 이력"]')).toBeNull(); expect(field('TSV 붙여넣기').value).toBe('부모 문서 원문 보존'); expect(grid.latest).not.toBeNull(); });

  it('restarts current permission polling after a same-project sheet switch and preserves B drafts on denial', async () => { vi.stubGlobal('crypto', webcrypto); vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] }); let denied = false; fetcher(url => /\/history(?:\?|$)/.test(url) ? Promise.resolve(historyResponse(historyList())) : denied && /\/git\/status(?:\?|$)/.test(url) ? Promise.resolve(historyResponse({ detail: { message: 'B의 현재 권한 없음' } }, 403)) : null); await render({ sheetId: 'sheet_one' }); await render({ sheetId: historyScope.sheetId }); await input('셀 값', '777'); await input('TSV 붙여넣기', 'B의 미저장 001'); await act(async () => button('시트 Git 이력').click()); await act(async () => { await new Promise(resolve => setTimeout(resolve, 50)); }); expect(container.querySelector('[aria-label="시트 Git 이력"]')).not.toBeNull(); denied = true; await act(async () => { await vi.advanceTimersByTimeAsync(3000); }); expect(container.querySelector('[aria-label="시트 Git 이력"]')).toBeNull(); expect(field('셀 값').value).toBe('777'); expect(field('TSV 붙여넣기').value).toBe('B의 미저장 001'); });

});

describe('standalone sheet layout', () => {
  it('uses the shared top bar and right panel tabs while an embedded sheet keeps its compact side area', async () => {
    fetcher(); await render();
    expect([...container.querySelectorAll('.doc-panel [role="tab"]')].map(tab => tab.textContent)).toEqual(['셀', '이력', '참조']);
    expect(container.querySelector('.doc-panel [aria-label="선택 셀 편집"]')).not.toBeNull();
    expect(container.querySelector('[aria-label="저장과 Git 상태"]')).toBeNull();
    expect(container.querySelector('button[aria-label="시트 메뉴"]')).not.toBeNull();
    expect(container.querySelector('.sheet-selection-actions')?.hasAttribute('data-empty')).toBe(true);
    expect(button('이 시트로 가져오기')).toBeDefined();
    await act(async () => root.render(null));
    fetcher(); await render({ embedded: true });
    expect(container.querySelector('[role="tab"]')).toBeNull();
    expect(container.querySelector('aside.doc-context.sheet-context[aria-label="선택 셀 편집"]')).not.toBeNull();
    expect(container.querySelector('.sheet-embedded')?.classList.contains('doc-v2')).toBe(false);
  });
});

