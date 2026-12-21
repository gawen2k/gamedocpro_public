import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import SettingsApp from './SettingsApp';
import McpGuide from './McpGuide';

let container: HTMLDivElement; let root: Root;
const navigate = vi.fn();
const guideUrl = `${window.location.origin}/api/v1/planning/local/mcp`;
function response(value: unknown, code = 200) { return new Response(JSON.stringify(value), { status: code, headers: { 'Content-Type': 'application/json' } }); }
function fetcher(custom?: (url: string, init: RequestInit) => Response | undefined) {
  const mock = vi.fn(async (url: string, init: RequestInit) => {
    const known = custom?.(url, init); if (known) return known;
    if (url.endsWith('/local-session')) return response({ token: 'settings-session' });
    if (url.endsWith('/projects')) return response({ items: [] });
    return response({}, 404);
  }); vi.stubGlobal('fetch', mock); return mock;
}
async function render(props: Partial<Parameters<typeof SettingsApp>[0]> = {}) { await act(async () => root.render(createElement(SettingsApp, { navigate, ...props }))); }
async function click(label: string) { const button = [...container.querySelectorAll<HTMLButtonElement>('button')].find(item => item.textContent === label); expect(button, label).toBeDefined(); await act(async () => button!.click()); }
const hidden = (id: string) => container.querySelector(`#settings-panel-${id}`)?.hasAttribute('hidden');
const tabs = () => [...container.querySelectorAll<HTMLButtonElement>('[role="tablist"][aria-label="설정 구역"] button[role="tab"]')];
beforeEach(() => {
  vi.useFakeTimers(); vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true); sessionStorage.clear(); navigate.mockClear();
  container = document.createElement('div'); document.body.append(container); root = createRoot(container);
});
afterEach(async () => { await act(async () => root.unmount()); container.remove(); sessionStorage.clear(); vi.restoreAllMocks(); vi.unstubAllGlobals(); vi.useRealTimers(); });

describe('settings page', () => {
  it('focuses the settings heading without leaving its text selected', async () => {
    fetcher(); await render();
    const heading = container.querySelector('h1');
    expect(heading?.textContent).toBe('설정');
    expect(document.activeElement).toBe(heading);
    expect(window.getSelection()?.toString()).toBe('');
    const range = document.createRange();
    range.selectNodeContents(heading!.firstChild!);
    const selection = window.getSelection()!;
    selection.removeAllRanges();
    selection.addRange(range);
    document.dispatchEvent(new Event('selectionchange'));
    expect(selection.toString()).toBe('');
    expect(document.activeElement).toBe(heading);
  });
  it('opens on the AI connection, shows the runtime facts and asks only for projects', async () => {
    const mock = fetcher(); await render();
    expect(tabs().map(tab => tab.textContent)).toEqual(['외부 AI 연결', '실행 환경']);
    expect(hidden('ai')).toBe(false); expect(hidden('runtime')).toBe(true);
    expect(mock.mock.calls.map(([url]) => url)).toEqual(expect.arrayContaining(['/api/v1/projects']));
    expect(mock.mock.calls.every(([url]) => ['/api/v1/local-session', '/api/v1/projects'].includes(url))).toBe(true);
    expect(container.querySelector('a[href="/main"]')).not.toBeNull();
    await click('실행 환경');
    expect(hidden('runtime')).toBe(false); expect(hidden('ai')).toBe(true);
    expect(container.querySelector('#settings-panel-runtime')!.textContent).toContain('실행한 터미널');
  });
  it('opens the MCP guide in place without navigating away', async () => {
    fetcher(); await render();
    const toggle = container.querySelector<HTMLButtonElement>('button[aria-controls="settings-mcp-guide-panel"]')!;
    await act(async () => toggle.click());
    expect(navigate).not.toHaveBeenCalled(); expect(toggle.getAttribute('aria-expanded')).toBe('true');
    expect(container.querySelector<HTMLInputElement>('#settings-mcp-guide-url')?.value).toBe(guideUrl);
    await click('안내 닫기');
    expect(container.querySelector('#settings-mcp-guide-panel')).toBeNull();
  });
  it('switches real tab panels via click and keyboard and keeps only the active panel visible', async () => {
    fetcher(); await render({ projectScope: { projectId: 'proj_alpha' } });
    expect(tabs().map(tab => tab.textContent)).toEqual(['외부 AI 연결', '프로젝트', '실행 환경']);
    const [ai, project, runtime] = tabs();
    expect(ai.getAttribute('aria-selected')).toBe('true');
    const key = (target: HTMLElement, name: string) => act(async () => { target.dispatchEvent(new KeyboardEvent('keydown', { key: name, bubbles: true })); });
    ai.focus();
    await key(ai, 'ArrowDown');
    expect(document.activeElement).toBe(project); expect(project.getAttribute('aria-selected')).toBe('true');
    expect(hidden('ai')).toBe(true); expect(hidden('project')).toBe(false);
    await key(project, 'End');
    expect(document.activeElement).toBe(runtime); expect(hidden('runtime')).toBe(false); expect(hidden('project')).toBe(true);
    await key(runtime, 'ArrowDown');
    expect(document.activeElement).toBe(ai);
    await key(ai, 'ArrowUp');
    expect(document.activeElement).toBe(runtime);
    await key(runtime, 'Home');
    expect(document.activeElement).toBe(ai); expect(hidden('ai')).toBe(false); expect(hidden('runtime')).toBe(true);
  });
  it('organizes project info, settings, and diagnostics as sub-tabs under the 프로젝트 tab', async () => {
    await import('./SettingsProjectPanel');
    await import('./ProjectDiagnosticsPanel');
    fetcher(url => {
      if (url.endsWith('/projects/proj_alpha')) return response({ id: 'proj_alpha', name: '별빛 원정대', description: '협동 RPG', local_path: '/tmp/proj', created_at: '2026-12-01T00:00:00Z', last_opened_at: '2026-12-17T00:00:00Z', availability: 'available', saved: true, has_git_history: true, synced: false });
      if (url.endsWith('/projects/proj_alpha/name')) return response({ name: '별빛 원정대', digest: 'a'.repeat(64) });
      if (url.endsWith('/projects/proj_alpha/base-world')) return response({ state: 'none', link: null, digest: 'b'.repeat(64), name: null, resources: [], missing_modules: [] });
      return undefined;
    });
    await render({ projectScope: { projectId: 'proj_alpha' } });
    await act(async () => container.querySelector<HTMLButtonElement>('#settings-tab-project')!.click());
    const settle = () => act(async () => { await vi.advanceTimersByTimeAsync(20); });
    await settle();
    const subTabs = [...container.querySelectorAll<HTMLButtonElement>('[role="tablist"][aria-label="프로젝트 관리 항목"] button[role="tab"]')];
    expect(subTabs.map(button => button.textContent)).toEqual(['정보', '설정', '진단']);
    expect(container.textContent).toContain('별빛 원정대');
    expect(container.textContent).toContain('프로젝트 홈 열기');
    expect(container.querySelectorAll('.project-backup-trigger')).toHaveLength(2);
    await act(async () => subTabs[1].click()); await settle();
    expect(container.textContent).toContain('기반 세계관');
    await act(async () => subTabs[2].click()); await settle();
    expect(container.querySelector('.project-diagnostics-embedded')).not.toBeNull();
  });
});

describe('MCP guide page', () => {
  it('explains the token steps with this page address and links to the settings without any request', async () => {
    const mock = fetcher();
    await act(async () => root.render(createElement(McpGuide, { navigate })));
    expect(container.querySelector<HTMLInputElement>('#mcp-guide-url')?.value).toBe(guideUrl);
    expect([...container.querySelectorAll('ol > li > strong')].map(item => item.textContent)).toEqual(['GameDocPro 실행', '프로젝트 토큰 발급', 'AI에 주소와 토큰 추가', '연결 확인']);
    expect(container.querySelector('ol code')?.textContent).toBe('Authorization: Bearer');
    expect(container.textContent).toContain('diff를 확인하고 골라서 커밋');
    expect(container.querySelector('a[href="/settings"]')).not.toBeNull();
    expect(mock).not.toHaveBeenCalled();
  });
  it('copies the MCP address and asks for a manual copy when the clipboard is unavailable', async () => {
    fetcher(); const writeText = vi.fn(async () => undefined); vi.stubGlobal('navigator', { ...navigator, clipboard: { writeText } });
    await act(async () => root.render(createElement(McpGuide, { navigate }))); await click('복사');
    expect(writeText).toHaveBeenCalledWith(guideUrl); expect(container.textContent).toContain('MCP 주소를 복사했습니다.');
    writeText.mockRejectedValueOnce(new Error('denied')); await click('복사');
    expect(container.textContent).toContain('주소를 선택해 직접 복사해 주세요.');
  });
});
