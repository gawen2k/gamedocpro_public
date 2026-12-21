import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import ProjectSettingsDialog from './ProjectSettingsDialog';
vi.mock('./LocalPlanningTokens', () => ({ default: () => createElement('div', { 'data-testid': 'local-tokens' }, '로컬 MCP 연결') }));

const project = { id: 'proj_home', name: '별빛 원정대', description: '협동 로그라이트', local_path: '/tmp/proj', created_at: '2026-11-20T00:00:00Z', last_opened_at: '2026-11-26T00:00:00Z', availability: 'available', saved: true, has_git_history: true, synced: false };
let container: HTMLDivElement; let root: Root;
beforeEach(() => { vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true); container = document.createElement('div'); document.body.append(container); root = createRoot(container); });
afterEach(async () => { await act(async () => root.unmount()); container.remove(); vi.unstubAllGlobals(); });
const json = (body: unknown) => new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });

describe('project settings popup', () => {
  it('shows project facts, saves the offline contributor name and lists MCP tokens; Escape closes it', async () => {
    const fetcher = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes('local-session')) return json({ token: 'local-token' });
      if (url.includes('local-contributor')) return json(init?.method === 'PUT' ? { name: '지훈' } : { name: '민지' });
      return json(project);
    });
    vi.stubGlobal('fetch', fetcher);
    const onClose = vi.fn(); const navigate = vi.fn();
    await act(async () => root.render(createElement(ProjectSettingsDialog, { scope: { projectId: 'proj_home' }, projectName: '별빛 원정대', navigate, onClose })));
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 10)); });
    const dialog = container.querySelector('[role="dialog"]')!;
    expect(dialog.getAttribute('aria-modal')).toBe('true'); expect(dialog.textContent).toContain('프로젝트 설정'); expect(dialog.textContent).toContain('협동 로그라이트');
    expect(container.querySelector('[data-testid="local-tokens"]')).not.toBeNull();
    const input = container.querySelector<HTMLInputElement>('#local-contributor-name')!;
    expect(input.value).toBe('민지');
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, '지훈');
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await act(async () => input.form!.requestSubmit());
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 10)); });
    const call = fetcher.mock.calls.find(([url, init]) => String(url).includes('local-contributor') && init?.method === 'PUT');
    expect(JSON.parse(String(call?.[1]?.body))).toEqual({ name: '지훈' });
    expect(container.textContent).toContain('이후 저장하는 변경부터 기록합니다');
    await act(async () => { window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true })); });
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('renames the project as an uncommitted project.yaml save and refreshes the facts', async () => {
    const digest = 'a'.repeat(64); let current = '별빛 원정대';
    const fetcher = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes('local-session')) return json({ token: 'local-token' });
      if (url.includes('local-contributor')) return json({ name: null });
      if (/\/name(?:\?|$)/.test(url)) {
        if (init?.method === 'PUT') { current = JSON.parse(String(init.body)).name; return json({ saved: true, committed: false, operation_id: 'op_rename', name: current }); }
        return json({ name: current, digest });
      }
      return json({ ...project, name: current });
    });
    vi.stubGlobal('fetch', fetcher);
    const written = vi.fn(); window.addEventListener('gdp:project-written', written);
    const navigate = vi.fn();
    await act(async () => root.render(createElement(ProjectSettingsDialog, { scope: { projectId: 'proj_home' }, projectName: '별빛 원정대', navigate, onClose: vi.fn() })));
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 10)); });
    const input = container.querySelector<HTMLInputElement>('#project-rename-name')!;
    const button = input.form!.querySelector<HTMLButtonElement>('button[type="submit"]')!;
    expect(input.value).toBe('별빛 원정대'); expect(button.disabled).toBe(true);
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, '  달빛 원정대 ');
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
    expect(button.disabled).toBe(false);
    await act(async () => input.form!.requestSubmit());
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 10)); });
    const call = fetcher.mock.calls.find(([url, init]) => String(url).includes('/name') && init?.method === 'PUT');
    const body = JSON.parse(String(call?.[1]?.body));
    expect(body.name).toBe('달빛 원정대'); expect(body.expected_digest).toBe(digest); expect(body.request_id).toMatch(/^req_[0-9a-f]{32}$/);
    expect(new Headers(call?.[1]?.headers).get('Idempotency-Key')).toBeTruthy();
    expect(container.querySelector('.project-settings-facts')!.textContent).toContain('달빛 원정대');
    expect(container.textContent).toContain('project.yaml을 커밋하면');
    expect(written.mock.calls.some(([event]) => (event as CustomEvent).detail.path === '/name')).toBe(true);
    const link = [...container.querySelectorAll('a')].find(item => item.textContent === '변경 사항 열기')!;
    await act(async () => link.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true, button: 0 })));
    expect(navigate).toHaveBeenCalledWith('/p/proj_home/changes');
    window.removeEventListener('gdp:project-written', written);
  });
});
