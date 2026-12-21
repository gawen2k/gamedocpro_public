import { webcrypto } from 'node:crypto';
import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { Project } from './project';
import { projectRestoreOpenEvent } from './projectBackup';
import { project as restored, response, restoredView } from './projectBackup.testFixtures';
import ProjectEntry from './ProjectEntry';
import { settingsOpenEvent } from './settingsDialog';
import { readCurrentProject, rememberProjectRoute, WorkspaceModeSwitch } from './WorkspaceModeSwitch';

let container: HTMLDivElement; let root: Root; const navigate = vi.fn();
beforeEach(() => {
  sessionStorage.clear(); localStorage.clear(); navigate.mockReset(); window.history.replaceState(null, '', '/main');
  vi.stubGlobal('crypto', webcrypto); vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  container = document.createElement('div'); document.body.append(container); root = createRoot(container);
});
afterEach(async () => { await act(async () => root.unmount()); container.remove(); sessionStorage.clear(); localStorage.clear(); window.history.replaceState(null, '', '/'); vi.unstubAllGlobals(); });

const settle = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 20)); });
function item(id: string, name: string, extra: Partial<Project> = {}): Project {
  return { id, name, description: '', local_path: `/tmp/${id}`, created_at: '2026-11-01T00:00:00Z', last_opened_at: '2026-11-20T00:00:00Z', availability: 'available', saved: true, has_git_history: true, synced: false, ...extra } as Project;
}
const alpha = item('proj_alpha', '알파', { last_opened_at: '2026-11-20T00:00:00Z' });
const beta = item('proj_beta', '베타', { last_opened_at: '2026-11-22T00:00:00Z' });
const gamma = item('proj_gamma', '구름', { last_opened_at: '2026-11-21T00:00:00Z' });
type Server = { projects?: Project[]; override?: (url: string, options: RequestInit) => Promise<Response> | Response | undefined };
function serve({ projects = [], override }: Server) {
  const mock = vi.fn(async (url: string, options: RequestInit = {}) => {
    const custom = override?.(url, options); if (custom) return custom;
    if (url.endsWith('/config')) return response({ default_parent: '/approved' });
    if (url.includes('/local-session')) return response({ token: 'local-token' });
    if (url.endsWith('/projects')) return response({ items: projects });
    const opened = /\/projects\/([^/]+)\/open$/.exec(url);
    if (opened) return response(projects.find(value => value.id === opened[1]));
    throw new Error(`Unexpected request ${url}`);
  });
  vi.stubGlobal('fetch', mock); return mock;
}
const posts = (mock: ReturnType<typeof serve>) => mock.mock.calls.filter(([, options]) => options?.method === 'POST');
const toggle = () => [...container.querySelectorAll('button')].find(button => button.textContent === 'PROJECT')!;
const menu = () => container.querySelector<HTMLElement>('[role="group"][aria-label="프로젝트 목록"]');
const names = () => [...menu()!.querySelectorAll('.workspace-project-name')].map(node => node.textContent);
const button = (text: string) => [...container.querySelectorAll<HTMLButtonElement>('button')].find(value => value.textContent === text);
async function showMenu() { await act(async () => root.render(createElement(WorkspaceModeSwitch, { navigate }))); await act(async () => toggle().click()); await settle(); }
async function showEntry() { await act(async () => root.render(createElement(ProjectEntry, { navigate }))); await settle(); }
const choose = async (name: string) => { await act(async () => [...menu()!.querySelectorAll('a')].find(link => link.textContent!.includes(name))!.click()); await settle(); };

describe('settings and PROJECT controls', () => {
  it('has only 설정 and PROJECT, and 설정 opens the settings popup in place', async () => {
    serve({}); const seen = vi.fn(); window.addEventListener(settingsOpenEvent, seen);
    try {
      await act(async () => root.render(createElement(WorkspaceModeSwitch, { navigate })));
      expect([...container.querySelector('nav[aria-label="화면 전환"]')!.children].map(node => node.textContent)).toEqual(['설정', 'PROJECT']);
      await act(async () => container.querySelector<HTMLAnchorElement>('a[href="/settings"]')!.click());
      expect(seen).toHaveBeenCalledOnce(); expect(navigate).not.toHaveBeenCalled();
    } finally { window.removeEventListener(settingsOpenEvent, seen); }
  });
  it('lists recent projects first, marks the current one and keeps 새 프로젝트 last', async () => {
    window.history.replaceState(null, '', '/p/proj_alpha/docs'); serve({ projects: [alpha, beta, gamma] });
    await showMenu();
    expect(names()).toEqual(['베타', '구름', '알파']);
    expect(menu()!.querySelector('[aria-current="true"]')!.textContent).toContain('알파');
    expect(menu()!.lastElementChild!.textContent).toBe('새 프로젝트');
    await act(async () => menu()!.querySelector<HTMLAnchorElement>('a[href="/projects/new"]')!.click());
    expect(navigate).toHaveBeenCalledWith('/projects/new'); expect(menu()).toBeNull();
  });
  it('opens another project on its editing screen and only closes for the one already being edited', async () => {
    window.history.replaceState(null, '', '/p/proj_alpha/docs'); const mock = serve({ projects: [alpha, gamma] });
    await showMenu(); await choose('알파');
    expect(menu()).toBeNull(); expect(posts(mock)).toHaveLength(0);
    await act(async () => toggle().click()); await settle(); await choose('구름');
    expect(navigate).toHaveBeenCalledWith('/p/proj_gamma/docs', false);
    expect((posts(mock)[0][1]!.headers as Record<string, string>)['X-GDP-Session']).toBe('local-token');
  });
  it('keeps 새 프로젝트 available while the list is pending or failing, and reads the list again on request', async () => {
    serve({ override: url => url.endsWith('/projects') ? new Promise<Response>(() => {}) : undefined });
    await showMenu();
    expect(menu()!.textContent).toContain('불러오는 중'); expect(menu()!.textContent).toContain('새 프로젝트');
    await act(async () => toggle().click());
    serve({ override: url => url.endsWith('/projects') ? response({ detail: { message: '목록 오류' } }, 503) : undefined });
    await act(async () => toggle().click()); await settle();
    expect(menu()!.querySelector('[role="alert"]')!.textContent).toContain('목록 오류'); expect(menu()!.textContent).toContain('새 프로젝트');
    expect(menu()!.textContent).not.toContain('프로젝트가 없습니다');
    serve({ projects: [alpha] }); await act(async () => button('목록 다시 불러오기')!.click()); await settle();
    expect(names()).toEqual(['알파']);
  });
  it('closes on Escape with focus back on PROJECT, and on an outside press', async () => {
    serve({ projects: [alpha] }); await showMenu();
    await act(async () => { document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })); });
    expect(menu()).toBeNull(); expect(document.activeElement).toBe(toggle());
    await act(async () => toggle().click()); expect(menu()).not.toBeNull();
    await act(async () => { document.body.dispatchEvent(new Event('pointerdown', { bubbles: true })); });
    expect(menu()).toBeNull();
  });
  it('offers a stopped restored project its result and never starts it by itself', async () => {
    const seen = vi.fn(); window.addEventListener(projectRestoreOpenEvent, seen);
    const mock = serve({ projects: [restored], override: url => /\/open(?:\?|$)/.test(url) ? response({ detail: { message: '먼저 작업 시작을 선택해 주세요.' } }, 409) : url.endsWith('/restore') ? response({ view: restoredView(), continuation: null }) : undefined });
    try {
      await showMenu(); await choose(restored.name);
      expect(seen).not.toHaveBeenCalled(); expect(navigate).not.toHaveBeenCalled();
      await act(async () => button('복원 결과/작업 시작 계속')!.click());
      expect((seen.mock.calls[0][0] as CustomEvent).detail).toEqual({ view: restoredView(), continuation: null });
      expect(mock.mock.calls.some(([url]) => url.includes('/activate'))).toBe(false);
    } finally { window.removeEventListener(projectRestoreOpenEvent, seen); }
  });
  it.each([401, 403, 404])('hides restore details when their lookup answers %s', async status => {
    serve({ projects: [restored], override: url => /\/open(?:\?|$)/.test(url) ? response({ detail: { message: '열 수 없습니다.' } }, 409) : url.endsWith('/restore') ? response({ detail: { message: '/private/path secret-token' } }, status) : undefined });
    await showMenu(); await choose(restored.name);
    expect(button('복원 결과/작업 시작 계속')).toBeUndefined(); expect(container.textContent).not.toContain('secret-token'); expect(menu()!.querySelector('[role="alert"]')).not.toBeNull();
  });
  it('drops a late open answer after the menu was closed', async () => {
    let deliver: ((value: Response) => void) | undefined;
    serve({ projects: [alpha], override: url => /\/open(?:\?|$)/.test(url) ? new Promise<Response>(resolve => { deliver = resolve; }) : undefined });
    await showMenu(); await choose('알파'); await act(async () => toggle().click());
    await act(async () => deliver!(response(alpha))); await settle();
    expect(navigate).not.toHaveBeenCalled();
  });
});

describe('the current project as the main screen', () => {
  it('remembers only project routes and returns from an information page to the editing screen', () => {
    rememberProjectRoute('/settings'); expect(readCurrentProject()).toBeNull();
    rememberProjectRoute('/p/proj_alpha/docs/doc_1'); expect(readCurrentProject()).toEqual({ id: 'proj_alpha', route: '/p/proj_alpha/docs/doc_1' });
    rememberProjectRoute('/p/proj_gamma'); expect(readCurrentProject()).toEqual({ id: 'proj_gamma', route: '/p/proj_gamma/docs' });
  });
  it('continues the current project without writing, even when another one was opened later', async () => {
    rememberProjectRoute('/p/proj_alpha/sheets'); const mock = serve({ projects: [alpha, beta] }); await showEntry();
    expect(navigate.mock.calls).toEqual([['/p/proj_alpha/sheets', true]]); expect(posts(mock)).toHaveLength(0);
  });
  it('falls back to the most recent project when the current one is gone', async () => {
    rememberProjectRoute('/p/proj_gamma/docs'); serve({ projects: [alpha, beta] }); await showEntry();
    expect(navigate.mock.calls).toEqual([['/p/proj_beta/docs', true]]);
  });
  it('only asks to create a project when there is none', async () => {
    serve({}); await showEntry();
    expect(container.querySelector('main')!.textContent).toBe('프로젝트가 없습니다작업을 시작하려면 먼저 프로젝트를 만들어 주세요.새 프로젝트');
    expect(navigate).not.toHaveBeenCalled(); await act(async () => button('새 프로젝트')!.click()); expect(navigate).toHaveBeenCalledWith('/projects/new');
  });
  it('reports an unreadable list instead of claiming there is no project, and retries', async () => {
    serve({ override: url => url.endsWith('/projects') ? response({ detail: { message: '목록 오류' } }, 500) : undefined }); await showEntry();
    expect(container.querySelector('[role="alert"]')!.textContent).toContain('목록 오류'); expect(container.textContent).not.toContain('프로젝트가 없습니다');
    serve({ projects: [alpha] }); await act(async () => button('다시 시도')!.click()); await settle();
    expect(navigate).toHaveBeenCalledWith('/p/proj_alpha/docs', true);
  });
});
