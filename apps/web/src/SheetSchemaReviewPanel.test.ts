import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, createElement, useLayoutEffect, type ReactNode } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import SheetSchemaReviewPanel from './SheetSchemaReviewPanel';
import { readSchemaReviewHint, type SheetSchemaReviewView } from './schemaReview';
import { installRowProposalGuard } from './rowProposalGuard';
import { applied, conflicted, digest, page, response, review, schema, schemaView, scope } from './schemaReview.testFixtures';
let container: HTMLDivElement; let root: Root; let counter = 0;
beforeEach(() => { scope.projectId = `proj_${(++counter).toString(16).padStart(32, '0')}`; sessionStorage.clear(); vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true); container = document.createElement('div'); document.body.append(container); root = createRoot(container); });
afterEach(async () => { await act(async () => root.unmount()); container.remove(); sessionStorage.clear(); vi.unstubAllGlobals(); });
function button(name: string) { return [...container.querySelectorAll<HTMLButtonElement>('button')].find(item => item.textContent === name); }
async function click(name: string) { expect(button(name)).toBeDefined(); await act(async () => { button(name)!.click(); }); }
async function field(label: string, value: string) {
  await act(async () => { const input = container.querySelector<HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement>(`[aria-label="${label}"]`)!;
    expect(input).not.toBeNull(); const prototype = input instanceof HTMLSelectElement ? HTMLSelectElement.prototype : input instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    Object.getOwnPropertyDescriptor(prototype, 'value')!.set!.call(input, value); input.dispatchEvent(new Event(input instanceof HTMLSelectElement ? 'change' : 'input', { bubbles: true }));
  });
}
function Observer({ children, commit }: { children: ReactNode; commit?: () => void }) { useLayoutEffect(() => { commit?.(); }); return children; }
type Options = Partial<Parameters<typeof SheetSchemaReviewPanel>[0]> & { commit?: () => void };
async function render(options: Options = {}) { await act(async () => root.render(createElement(Observer, { commit: options.commit, children: createElement(SheetSchemaReviewPanel, { scope: { ...scope }, current: schemaView(), visible: true, disabled: false, canRead: () => true, canWrite: () => true, onClose: vi.fn(), ...options }) }))); }
type Request = { url: string; options: RequestInit; body: Record<string, unknown> | null };
function fetcher(handler: (value: Request) => Promise<Response> | Response) {
  const mock = vi.fn(async (url: string, options: RequestInit = {}) => url.includes('/local-session') ? response({ token: 'schema-review-panel' }) : handler({ url, options, body: options.body ? JSON.parse(options.body as string) : null }));
  vi.stubGlobal('fetch', mock); return mock;
}
function prepared(body: Record<string, unknown>, loss = 0): SheetSchemaReviewView {
  const value = review({ request_id: body.request_id as string, expected_schema_digest: body.expected_schema_digest as string });
  value.preview!.after_schema.columns = body.columns as NonNullable<SheetSchemaReviewView['preview']>['after_schema']['columns'];
  value.preview!.added_column_ids = value.preview!.after_schema.columns.filter(column => !schema().columns.some(old => old.id === column.id)).map(column => column.id).sort();
  value.preview!.removed_column_ids = schema().columns.filter(column => !value.preview!.after_schema.columns.some(next => next.id === column.id)).map(column => column.id).sort();
  value.preview!.discarded_values = loss; return value;
}
function posts(mock: ReturnType<typeof fetcher>, path: string) { return mock.mock.calls.filter(([url, options]) => options?.method === 'POST' && url.includes(path)); }
function frozen([url, request]: [string, RequestInit?]) { const options = request ?? {}; return { url, body: options.body, key: (options.headers as Record<string, string>)['Idempotency-Key'] }; }
async function prepare() { await field('열 1 이름', '최대 체력'); await click('전체 열 변경 검토'); }

describe('explicit whole-sheet definition review panel', () => {
  it('acknowledges a now-conflicted prepare only through its original POST and leaves new review decisions explicit', async () => {
    let value: SheetSchemaReviewView | null = null; let lost = true;
    const mock = fetcher(({ url, options, body }) => {
      if (options.method === 'POST') { value ??= prepared(body!); if (lost) throw new TypeError('lost prepare'); return response(conflicted(value)); }
      return response(url.includes('/sheets/') ? page(value ? [conflicted(value)] : []) : conflicted(value!));
    });
    await render(); await prepare(); const original = posts(mock, '/schema-reviews')[0];
    await click('저장된 열 검토 확인'); expect(readSchemaReviewHint(scope, 'sheet_one')?.pending?.action).toBe('prepare');
    lost = false; await click('원래 열 변경 요청 그대로 확인');
    expect(frozen(posts(mock, '/schema-reviews')[1])).toEqual(frozen(original)); expect(readSchemaReviewHint(scope, 'sheet_one')?.pending).toBeNull();
    expect(button('열 검토 폐기')!.disabled).toBe(false); expect(posts(mock, '/apply')).toHaveLength(0);
    await render(); expect(posts(mock, '/schema-reviews')).toHaveLength(2);
  });
  it('keeps hidden panels read-free and prepares a real before/after review before explicit apply', async () => {
    let value: SheetSchemaReviewView | null = null; const saved = vi.fn(); const onApplied = vi.fn(); const stop = installRowProposalGuard(scope, 'sheet_one', () => false, vi.fn(), saved);
    const mock = fetcher(({ url, options, body }) => {
      if (url.includes('/apply')) return response(applied(value!));
      if (options.method === 'POST') { value = prepared(body!); return response(value); }
      return response(url.includes('/sheets/') ? page(value ? [value] : []) : value);
    });
    await render({ visible: false, onApplied }); expect(mock).not.toHaveBeenCalled(); await render({ onApplied }); await prepare();
    expect(posts(mock, '/schema-reviews')).toHaveLength(1); expect(posts(mock, '/apply')).toHaveLength(0); expect(container.textContent).toContain('전체 2행 · 영향 0행'); expect(container.querySelector('script')).toBeNull();
    expect(value!.preview!.before_schema.description).toBe('시트 설명 보존'); expect(value!.preview!.after_schema.description).toBe('시트 설명 보존');
    await click('검토한 열 변경 적용'); expect(saved).toHaveBeenCalledOnce(); expect(onApplied).toHaveBeenCalledOnce(); expect(container.textContent).toContain('커밋 전 변경 · 커밋은 변경 사항 화면에서 합니다'); expect(container.textContent).not.toContain('Git 보존'); stop();
  });
  it('keeps a lost prepare body across newer source props and GETs until the original POST is confirmed', async () => {
    let value: SheetSchemaReviewView | null = null; let lost = true;
    const mock = fetcher(({ url, options, body }) => {
      if (options.method === 'POST') { value = prepared(body!); if (lost) throw new TypeError('lost prepare'); return response(value); }
      return response(url.includes('/sheets/') ? page(value ? [value] : []) : value);
    });
    await render(); await prepare(); const original = posts(mock, '/schema-reviews')[0];
    await render({ current: { ...schemaView(), digest: 'd'.repeat(64) } }); await click('저장된 열 검토 확인');
    expect(readSchemaReviewHint(scope, 'sheet_one')?.pending?.action).toBe('prepare'); expect(container.querySelector<HTMLInputElement>('[aria-label="열 1 이름"]')!.value).toBe('최대 체력');
    lost = false; await click('원래 열 변경 요청 그대로 확인'); expect(frozen(posts(mock, '/schema-reviews')[1])).toEqual(frozen(original)); expect(readSchemaReviewHint(scope, 'sheet_one')?.pending).toBeNull(); expect(posts(mock, '/apply')).toHaveLength(0);
  });
  it('preserves an unknown apply after a conflicted GET and uses the original decision receipt', async () => {
    let value: SheetSchemaReviewView | null = null; let lost = true; let stale = false;
    const mock = fetcher(({ url, options, body }) => {
      if (url.includes('/apply')) { if (lost) throw new TypeError('lost apply'); return response(applied(value!)); }
      if (options.method === 'POST') { value = prepared(body!); return response(value); }
      const result = value && stale ? conflicted(value) : value; return response(url.includes('/sheets/') ? page(result ? [result] : []) : result);
    });
    await render(); await prepare(); await click('검토한 열 변경 적용'); const original = posts(mock, '/apply')[0]; stale = true; await click('저장된 열 검토 확인');
    expect(container.querySelector('[aria-label="열 정의 변경 전후"]')).toBeNull(); expect(readSchemaReviewHint(scope, 'sheet_one')?.pending?.action).toBe('apply');
    lost = false; await click('원래 열 변경 요청 그대로 확인'); expect(frozen(posts(mock, '/apply')[1])).toEqual(frozen(original)); expect(readSchemaReviewHint(scope, 'sheet_one')?.pending).toBeNull();
  });
  it('hides both source fields and review evidence on revocation while preserving the pending decision', async () => {
    let value: SheetSchemaReviewView | null = null; let denied = false;
    fetcher(({ url, options, body }) => {
      if (denied) return response({ detail: { message: '현재 권한 회수' } }, 403);
      if (url.includes('/apply')) throw new TypeError('lost apply');
      if (options.method === 'POST') { value = prepared(body!); return response(value); }
      return response(url.includes('/sheets/') ? page(value ? [value] : []) : value);
    });
    await render(); await prepare(); await click('검토한 열 변경 적용'); const original = readSchemaReviewHint(scope, 'sheet_one')?.pending;
    denied = true; await click('저장된 열 검토 확인'); expect(container.querySelector('[aria-label="열 1 이름"]')).toBeNull(); expect(container.querySelector('[data-schema-review-id]')).toBeNull(); expect(readSchemaReviewHint(scope, 'sheet_one')?.pending).toEqual(original);
    denied = false; await click('저장된 열 검토 확인'); expect(container.querySelector<HTMLInputElement>('[aria-label="열 1 이름"]')!.value).toBe('최대 체력'); expect(readSchemaReviewHint(scope, 'sheet_one')?.pending).toEqual(original);
  });
  it('requires explicit loss review and current draft protection before any value-removing apply', async () => {
    let value: SheetSchemaReviewView | null = null; let dirty = true; const stop = installRowProposalGuard(scope, 'sheet_one', () => dirty, vi.fn(), vi.fn());
    const mock = fetcher(({ url, options, body }) => {
      if (url.includes('/apply')) return response(applied(value!));
      if (options.method === 'POST') { value = prepared(body!, 2); return response(value); }
      return response(url.includes('/sheets/') ? page() : value);
    });
    await render(); dirty = false; await field('열 1 형식', 'formula');
    const allow = [...container.querySelectorAll<HTMLInputElement>('input[type=checkbox]')].find(input => input.parentElement!.textContent!.includes('기존 값 제거가 필요한'))!;
    await act(async () => allow.click()); await click('전체 열 변경 검토'); expect(button('검토한 열 변경 적용')!.disabled).toBe(true);
    const reviewed = [...container.querySelectorAll<HTMLInputElement>('input[type=checkbox]')].find(input => input.parentElement!.textContent!.includes('제거되는 2개 값'))!;
    await act(async () => reviewed.click()); dirty = true; await click('검토한 열 변경 적용'); expect(posts(mock, '/apply')).toHaveLength(0);
    dirty = false; await click('검토한 열 변경 적용'); expect(posts(mock, '/apply')).toHaveLength(1); stop();
  });
  it('restores an unknown column-ID allocation and authored input after remount and reuses its exact key', async () => {
    let lost = true; let value: SheetSchemaReviewView | null = null;
    const mock = fetcher(({ url, options, body }) => {
      if (/\/ids(?:\?|$)/.test(url)) { if (lost) throw new TypeError('lost issued IDs'); return response({ ids: ['col_added'] }); }
      if (options.method === 'POST') { value = prepared(body!); return response(value); }
      return response(url.includes('/sheets/') ? page() : value);
    });
    await render(); await click('열 추가'); await field('열 3 이름', '추가 열 원문'); await click('전체 열 변경 검토'); const original = posts(mock, '/ids')[0];
    expect(button('원래 열 식별자 요청 그대로 확인')).toBeDefined(); await act(async () => { root.unmount(); }); root = createRoot(container);
    await render(); expect(container.querySelector<HTMLInputElement>('[aria-label="열 3 이름"]')!.value).toBe('추가 열 원문');
    lost = false; await click('원래 열 식별자 요청 그대로 확인'); expect(frozen(posts(mock, '/ids')[1])).toEqual(frozen(original)); expect(posts(mock, '/schema-reviews')).toHaveLength(1); expect(posts(mock, '/apply')).toHaveLength(0);
  });
  it('preserves a hidden late request and never repeats it automatically when reopened', async () => {
    let value: SheetSchemaReviewView | null = null; let deliver: ((response: Response) => void) | undefined;
    const mock = fetcher(({ url, options, body }) => {
      if (options.method === 'POST') { value = prepared(body!); return new Promise<Response>(resolve => { deliver = resolve; }); }
      return response(url.includes('/sheets/') ? page(value ? [value] : []) : value);
    });
    await render(); await prepare(); await render({ visible: false }); await act(async () => deliver!(response(value)));
    expect(container.querySelector('section')).toBeNull(); await render(); await click('저장된 열 검토 확인'); expect(posts(mock, '/schema-reviews')).toHaveLength(1); expect(button('원래 열 변경 요청 그대로 확인')).toBeDefined();
  });
  it('blocks IME preparation and ignores the old project request in the first scope transition commit', async () => {
    let deliver: ((response: Response) => void) | undefined; let value: SheetSchemaReviewView;
    const mock = fetcher(({ url, options, body }) => {
      if (options.method === 'POST') { value = prepared(body!); return new Promise<Response>(resolve => { deliver = resolve; }); }
      return response(url.includes('/sheets/') ? page() : value);
    });
    await render(); await field('열 1 이름', '최대 체력'); const input = container.querySelector<HTMLInputElement>('[aria-label="열 1 이름"]')!;
    await act(async () => input.dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true }))); await click('전체 열 변경 검토'); expect(posts(mock, '/schema-reviews')).toHaveLength(0);
    await act(async () => input.dispatchEvent(new CompositionEvent('compositionend', { bubbles: true }))); await click('전체 열 변경 검토');
    const original = readSchemaReviewHint(scope, 'sheet_one')?.pending; const commits: unknown[] = [];
    await render({ scope: { ...scope, projectId: 'proj_other' }, disabled: true, commit: () => { commits.push({ evidence: container.querySelectorAll('[data-schema-review-id]').length, pending: !!button('원래 열 변경 요청 그대로 확인'), navigate: window.dispatchEvent(new Event('gdp:before-navigate', { cancelable: true })) }); } });
    expect(commits[0]).toEqual({ evidence: 0, pending: false, navigate: true }); await act(async () => deliver!(response(value))); expect(readSchemaReviewHint(scope, 'sheet_one')?.pending).toEqual(original); expect(container.querySelector('[data-schema-review-id]')).toBeNull();
  });
});
