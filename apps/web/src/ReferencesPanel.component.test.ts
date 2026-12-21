import { webcrypto } from 'node:crypto';
import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import ReferencesPanel from './ReferencesPanel';
import { historyReadDeniedEvent } from './historyReadAccess';
import type { ReferenceQueryInput } from './references';
import { searchBlockedEvent } from './search';
import { item, resolved, response, result, scope } from './references.testFixtures';

type Props = Parameters<typeof ReferencesPanel>[0];
let container: HTMLDivElement; let root: Root;
const docBase = { target_kind: 'doc' as const, resource_id: 'doc_target' };
beforeEach(() => { vi.stubGlobal('crypto', webcrypto); vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true); container = document.createElement('div'); document.body.appendChild(container); root = createRoot(container); });
afterEach(async () => { await act(async () => root.unmount()); container.remove(); vi.unstubAllGlobals(); });
const settle = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 20)); });
function button(name: string) { const value = [...container.querySelectorAll<HTMLButtonElement>('button')].find(entry => entry.textContent?.startsWith(name) || entry.getAttribute('aria-label')?.startsWith(name)); if (!value) throw new Error('Missing button ' + name); return value; }
async function click(name: string) { await act(async () => button(name).click()); await settle(); }
async function render(extra: Partial<Props> = {}) { await act(async () => root.render(createElement(ReferencesPanel, { scope, base: docBase, title: '대상 문서', navigate: vi.fn(() => true), onClose: vi.fn(), ...extra }))); await settle(); }
function queries(mock: ReturnType<typeof vi.fn>): ReferenceQueryInput[] { return mock.mock.calls.filter(([url]) => String(url).includes('/references/query')).map(([, init]) => JSON.parse(String((init as RequestInit).body)) as ReferenceQueryInput); }
function fetcher(custom?: (url: string, init: RequestInit) => Promise<Response> | undefined) {
  const mock = vi.fn(async (url: string, init: RequestInit) => {
    const override = custom?.(url, init); if (override) return override;
    if (url.includes('local-session')) return response({ token: 'references-session' });
    if (url.includes('/references/query')) return response(result(JSON.parse(String(init.body)) as ReferenceQueryInput));
    if (url.includes('/resolve')) return response(resolved());
    return response({});
  }); vi.stubGlobal('fetch', mock); return mock;
}

describe('U1 open, direction and selection', () => {
  it('loads incoming first, switches direction and narrows to the selected block', async () => {
    const mock = fetcher(); await render({ selection: { blockId: 'blk_selected' } });
    expect(queries(mock).at(-1)).toMatchObject({ direction: 'incoming', target: { target_kind: 'doc', resource_id: 'doc_target' } });
    expect(container.textContent).toContain('전체 1개 중 1개 표시'); expect(container.textContent).toContain('강화 규칙'); expect(container.textContent).toContain('본문 링크');
    await click('이 자료가 참조하는 곳');
    expect(queries(mock).at(-1)).toMatchObject({ direction: 'outgoing', target: { target_kind: 'doc' } });
    await act(async () => container.querySelector<HTMLInputElement>('.references-selection input')!.click()); await settle();
    expect(queries(mock).at(-1)).toMatchObject({ direction: 'outgoing', target: { target_kind: 'block', resource_id: 'doc_target', block_id: 'blk_selected' } });
  });
  it('hides the selection toggle without a selection and queries sheet and asset targets', async () => {
    const mock = fetcher(); await render(); expect(container.querySelector('.references-selection')).toBeNull();
    await render({ base: { target_kind: 'sheet', resource_id: 'sheet_cost' }, selection: { rowId: 'row_1' } }); expect(container.querySelector('.references-selection')).not.toBeNull();
    expect(queries(mock).at(-1)).toMatchObject({ target: { target_kind: 'sheet', resource_id: 'sheet_cost' } });
    await render({ base: { target_kind: 'asset', resource_id: 'asset_icon' } }); expect(queries(mock).at(-1)).toMatchObject({ target: { target_kind: 'asset', resource_id: 'asset_icon' } });
  });
  it('shows total and shown counts and reads the next page by cursor', async () => {
    const mock = fetcher((url, init) => { if (!url.includes('/references/query')) return; const body = JSON.parse(String(init.body)) as ReferenceQueryInput;
      return Promise.resolve(response(body.cursor ? result(body, [item({ source: { ...item().source, block_id: 'blk_two' } })], { total_count: 2 }) : result(body, [item()], { total_count: 2, has_more: true, next_cursor: 'cursor-1' }))); });
    await render(); expect(container.textContent).toContain('전체 2개 중 1개 표시'); await click('더 보기');
    expect(queries(mock).at(-1)).toMatchObject({ cursor: 'cursor-1' }); expect(container.textContent).toContain('전체 2개 중 2개 표시'); expect(container.querySelector('.history-more')).toBeNull();
  });
  it('marks a missing outgoing target without an open button and shows the recorded ID', async () => {
    fetcher((url, init) => { if (!url.includes('/references/query')) return; const body = JSON.parse(String(init.body)) as ReferenceQueryInput; return Promise.resolve(response(result(body, [item({ target: null, target_state: 'missing', target_id: 'doc_gone' })]))); });
    await render(); await click('이 자료가 참조하는 곳');
    expect(container.textContent).toContain('대상을 찾을 수 없음'); expect(container.textContent).toContain('doc_gone'); expect(container.querySelector('.references-open')).toBeNull();
  });
});

describe('U2 opening an item', () => {
  it('shows the existing edit protection notice and does not move when navigation is blocked', async () => {
    fetcher(); const navigate = vi.fn(() => { window.dispatchEvent(new Event(searchBlockedEvent)); return false; }); const onClose = vi.fn();
    await render({ navigate, onClose, editing: true }); await click('참조 열기');
    expect(navigate).toHaveBeenCalledTimes(1); expect(container.textContent).toContain('편집 중인 입력과 요청을 유지했습니다'); expect(container.querySelector('[data-reference-panel]')).not.toBeNull(); expect(onClose).not.toHaveBeenCalled();
  });
  it('moves to the verified pinned href when navigation is allowed', async () => {
    fetcher(); const navigate = vi.fn<(url: string) => boolean>(() => true); await render({ navigate }); await click('참조 열기');
    expect(navigate).toHaveBeenCalledWith(expect.stringContaining('/docs/doc_source?')); expect(navigate.mock.calls[0][0]).toContain('block=blk_source');
  });
  it('asks before opening a moved result and rejects an href for another project', async () => {
    fetcher((url) => url.includes('/resolve') ? Promise.resolve(response(resolved(undefined, { moved: true, status: 'moved' }))) : undefined); const navigate = vi.fn(() => true);
    await render({ navigate }); await click('참조 열기'); expect(navigate).not.toHaveBeenCalled(); expect(container.textContent).toContain('자료의 위치가 이동했습니다'); await click('최신 위치 열기'); expect(navigate).toHaveBeenCalledTimes(1);
    fetcher((url) => url.includes('/resolve') ? Promise.resolve(response(resolved('/p/proj_other/docs/doc_source?block=blk_source'))) : undefined); const other = vi.fn(() => true);
    await render({ navigate: other, base: { target_kind: 'doc', resource_id: 'doc_other_target' } }); await click('참조 열기'); expect(other).not.toHaveBeenCalled(); expect(container.querySelector('[role="alert"]')).not.toBeNull();
  });
});

describe('U3 distinct states', () => {
  it('shows zero results, a changed original, an unreadable source and a denial with different wording', async () => {
    fetcher((url, init) => { if (!url.includes('/references/query')) return; return Promise.resolve(response(result(JSON.parse(String(init.body)) as ReferenceQueryInput, []))); });
    await render(); expect(container.textContent).toContain('이 자료를 참조하는 곳이 없습니다.'); expect(container.querySelector('[role="alert"]')).toBeNull(); const empty = container.textContent;
    fetcher((url) => url.includes('/references/query') ? Promise.resolve(response({ detail: { code: 'stale_digest', message: '원본이 바뀌었습니다.' } }, 412)) : undefined);
    await render({ base: { target_kind: 'doc', resource_id: 'doc_a' } }); const changed = container.querySelector('[role="alert"]')!.textContent; expect(changed).toContain('다시 읽어 주세요'); expect(container.textContent).not.toContain('이 자료를 참조하는 곳이 없습니다.');
    fetcher((url) => url.includes('/references/query') ? Promise.resolve(response({ detail: { code: 'reference_source_invalid', message: '문서 원문을 해석하지 못했습니다.' } }, 409)) : undefined);
    await render({ base: { target_kind: 'doc', resource_id: 'doc_b' } }); const source = container.querySelector('[role="alert"]')!.textContent; expect(source).toContain('해석하지 못했습니다'); expect(source).not.toBe(changed); expect(empty).not.toContain('해석');
  });
  it('rereads after a 412 with the button', async () => {
    let calls = 0; const mock = fetcher((url, init) => { if (!url.includes('/references/query')) return; calls += 1; return Promise.resolve(calls === 1 ? response({ detail: { message: '바뀜' } }, 412) : response(result(JSON.parse(String(init.body)) as ReferenceQueryInput))); });
    await render(); await click('다시 읽기'); expect(queries(mock)).toHaveLength(2); expect(container.textContent).toContain('전체 1개 중 1개 표시'); expect(container.querySelector('[role="alert"]')).toBeNull();
  });
  it.each([401, 403, 404])('closes the panel and broadcasts the revocation on %s without a list', async status => {
    fetcher(url => url.includes('/references/query') ? Promise.resolve(response({ detail: { message: '권한 없음' } }, status)) : undefined); const onClose = vi.fn(); const seen = vi.fn(); window.addEventListener(historyReadDeniedEvent, seen);
    await render({ onClose }); window.removeEventListener(historyReadDeniedEvent, seen); expect(onClose).toHaveBeenCalled(); expect(seen).toHaveBeenCalled(); expect(container.querySelector('.references-item')).toBeNull();
  });
});

describe('U4 late answers', () => {
  it('drops an answer for the previous document after the panel target changed', async () => {
    let deliver: ((value: Response) => void) | undefined;
    const mock = fetcher((url, init) => { if (!url.includes('/references/query')) return; const body = JSON.parse(String(init.body)) as ReferenceQueryInput; if (body.target.resource_id === 'doc_old') return new Promise<Response>(resolve => { deliver = resolve; }); return Promise.resolve(response(result(body, [item({ source_title: '새 문서의 참조' })]))); });
    await render({ base: { target_kind: 'doc', resource_id: 'doc_old' } }); expect(container.textContent).toContain('불러오는 중');
    await render({ base: { target_kind: 'doc', resource_id: 'doc_new' } }); expect(container.textContent).toContain('새 문서의 참조');
    await act(async () => { deliver?.(response(result({ target: { target_kind: 'doc', resource_id: 'doc_old' } }, [item({ source_title: '이전 문서의 참조' })]))); }); await settle();
    expect(container.textContent).not.toContain('이전 문서의 참조'); expect(container.textContent).toContain('새 문서의 참조'); expect(queries(mock)).toHaveLength(2);
  });
  it('drops a late denial for the previous target instead of closing the new view', async () => {
    let deliver: ((value: Response) => void) | undefined; const onClose = vi.fn();
    fetcher((url, init) => { if (!url.includes('/references/query')) return; const body = JSON.parse(String(init.body)) as ReferenceQueryInput; if (body.target.resource_id === 'doc_old') return new Promise<Response>(resolve => { deliver = resolve; }); return Promise.resolve(response(result(body))); });
    await render({ base: { target_kind: 'doc', resource_id: 'doc_old' }, onClose }); await render({ base: { target_kind: 'doc', resource_id: 'doc_new' }, onClose });
    await act(async () => { deliver?.(response({ detail: { message: '권한 없음' } }, 403)); }); await settle();
    expect(onClose).not.toHaveBeenCalled(); expect(container.querySelector('.references-item')).not.toBeNull();
  });
});
