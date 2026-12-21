import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, createElement, StrictMode } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { webcrypto } from 'node:crypto';
import ProjectApp from './ProjectApp';
import { clearDraft } from './project';
import { beforeUIRefreshEvent, usePageRefreshGuard } from './usePageRefreshGuard';

let root: Root; let container: HTMLDivElement;
const response = (value: unknown, status = 200) => new Response(JSON.stringify(value), { status });
function allowed() { return window.dispatchEvent(new Event(beforeUIRefreshEvent, { cancelable: true })); }
function Harness({ blocked }: { blocked: boolean }) { usePageRefreshGuard(blocked); return null; }
beforeEach(() => {
  localStorage.clear(); sessionStorage.clear(); clearDraft();
  vi.stubGlobal('crypto', webcrypto); vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  container = document.createElement('div'); document.body.append(container); root = createRoot(container);
});
afterEach(async () => { await act(async () => root.unmount()); container.remove(); clearDraft(); localStorage.clear(); sessionStorage.clear(); vi.restoreAllMocks(); vi.unstubAllGlobals(); });
async function input(selector: string, value: string) {
  const field = container.querySelector<HTMLInputElement>(selector)!;
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(field, value);
    field.dispatchEvent(new Event('input', { bubbles: true })); field.blur();
  });
}
async function submit(selector = 'form') { await act(async () => { container.querySelector(selector)!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true })); }); }

describe('background page refresh protection', () => {
  it('uses the latest committed state and removes StrictMode listeners without changing ordinary navigation', async () => {
    await act(async () => root.render(createElement(StrictMode, null, createElement(Harness, { blocked: false }))));
    expect(allowed()).toBe(true);
    await act(async () => root.render(createElement(StrictMode, null, createElement(Harness, { blocked: true }))));
    expect(allowed()).toBe(false);
    expect(window.dispatchEvent(new Event('gdp:before-navigate', { cancelable: true }))).toBe(true);
    await act(async () => root.render(createElement(StrictMode, null, createElement(Harness, { blocked: false }))));
    expect(allowed()).toBe(true);
    await act(async () => root.render(createElement(StrictMode, null, createElement(Harness, { blocked: true }))));
    await act(async () => root.render(null));
    expect(allowed()).toBe(true);
  });

  it('retains project creation drafts', async () => {
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (url.endsWith('/config')) return response({ default_parent: '/approved' });
      if (url.includes('/local-session')) return response({ token: 'refresh-session' });
      throw new Error(`Unexpected project request ${url}`);
    }));
    const render = async (path: string) => { await act(async () => root.render(createElement(ProjectApp, { path, navigate: vi.fn() }))); };
    await render('/projects/new'); expect(allowed()).toBe(true);
    await input('input[maxlength="80"]', '보존할 프로젝트'); expect(allowed()).toBe(false);
    expect(container.querySelector<HTMLInputElement>('input[maxlength="80"]')!.value).toBe('보존할 프로젝트');
  });

  it('keeps an unconfirmed project creation and its fixed draft after leaving the form until the same request succeeds', async () => {
    let confirm = false;
    const writes: RequestInit[] = [];
    const fetcher = vi.fn(async (url: string, options: RequestInit) => {
      if (url.endsWith('/config')) return response({ default_parent: '/approved' });
      if (url.includes('/local-session')) return response({ token: 'refresh-session' });
      if (url.includes('/projects/proj_other')) return response({ detail: { message: '없는 프로젝트' } }, 404);
      if (url.endsWith('/projects')) {
        writes.push(options);
        if (!confirm) throw new TypeError('lost creation acknowledgement');
        return response({ id: 'confirmed_project' });
      }
      throw new Error(`Unexpected project request ${url}`);
    });
    vi.stubGlobal('fetch', fetcher);
    const render = async (path: string) => { await act(async () => root.render(createElement(ProjectApp, { path, navigate: vi.fn() }))); };
    await render('/projects/new'); await input('input[maxlength="80"]', '응답 미확인 프로젝트');
    await submit('.setup-panel');
    const draft = sessionStorage.getItem('gdp.project-draft.v1');
    await render('/p/proj_other'); expect(allowed()).toBe(false);
    expect(sessionStorage.getItem('gdp.project-draft.v1')).toBe(draft);
    expect(fetcher.mock.calls.filter(([url]) => url.endsWith('/projects'))).toHaveLength(1);
    await render('/projects/new');
    expect(container.querySelector<HTMLInputElement>('input[maxlength="80"]')!.value).toBe('응답 미확인 프로젝트');
    confirm = true; await submit('.setup-panel'); expect(allowed()).toBe(true);
    expect(sessionStorage.getItem('gdp.project-draft.v1')).not.toBe(draft);
    expect(writes).toHaveLength(2); expect(writes[1].body).toBe(writes[0].body);
    expect((writes[1].headers as Record<string, string>)['Idempotency-Key']).toBe((writes[0].headers as Record<string, string>)['Idempotency-Key']);
  });
});
