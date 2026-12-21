import { act, createElement, StrictMode } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from './apiError';
import { notifyHistoryReadDenied } from './historyReadAccess';
import ProjectDiagnosticsPanel from './ProjectDiagnosticsPanel';
import ProjectDiagnosticsTrigger from './ProjectDiagnosticsTrigger';
import { diagnosticsOpenEvent } from './projectDiagnostics';
import { diagnosticsExport, diagnosticsView, response, scope } from './projectDiagnostics.testFixtures';
import { stubProjectFetch } from './testFetch';

let container: HTMLDivElement; let root: Root;
const close = vi.fn(); const createUrl = vi.fn(); const revokeUrl = vi.fn();
beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true); close.mockClear(); createUrl.mockReset().mockReturnValue('blob:safe-diagnostics'); revokeUrl.mockReset();
  const NativeURL = URL; vi.stubGlobal('URL', class extends NativeURL { static createObjectURL = createUrl; static revokeObjectURL = revokeUrl; });
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
  container = document.createElement('div'); document.body.append(container); root = createRoot(container);
});
afterEach(async () => { await act(async () => root.unmount()); container.remove(); vi.restoreAllMocks(); vi.unstubAllGlobals(); });
async function render(strict = false) { await act(async () => root.render(strict ? createElement(StrictMode, null, createElement(ProjectDiagnosticsPanel, { scope, onClose: close })) : createElement(ProjectDiagnosticsPanel, { scope, onClose: close }))); }
function button(name: string) { return [...container.querySelectorAll<HTMLButtonElement>('button')].find(button => (button.getAttribute('aria-label') ?? button.textContent) === name)!; }
async function click(name: string) { await act(async () => button(name).click()); }
function fetcher() { const mock = vi.fn(async (url: string) => response(/\/diagnostics\/export(?:\?|$)/.test(url) ? diagnosticsExport() : diagnosticsView())); stubProjectFetch(mock); return mock; }

describe('current project diagnostics overlay preserves its host editor', () => {
  it('reads on explicit opening, separates saved/Git/remote and partial states, and only refreshes on request', async () => {
    const mock = fetcher(); await render(); expect(container.querySelector('[aria-label="현재 프로젝트 진단"]')).not.toBeNull(); expect(container.textContent).toContain('원본 저장됨'); expect(container.textContent).toContain('Git 기록 대기'); expect(container.textContent).toContain('원격 동기화 미확인'); expect(container.textContent).toContain('docs/private-broken.md'); expect(container.textContent).toContain('캐시가 없습니다'); expect(container.textContent).toContain('실제 AI 실행·이용 한도 확인과 다릅니다'); expect(mock).toHaveBeenCalledOnce();
    await click('진단 새로고침'); expect(mock).toHaveBeenCalledTimes(2); expect(mock.mock.calls.every(([url]) => url.endsWith('/diagnostics'))).toBe(true); expect(createUrl).not.toHaveBeenCalled();
  });
  it('keeps a focused composing input, file selection and undo hooks intact when mounted, read, refreshed and closed', async () => {
    const mock = fetcher(); const editor = document.createElement('textarea'); editor.value = '001 체력  한글 입력'; const file = document.createElement('input'); file.type = 'file'; const selected = [new File(['pending bytes'], 'chosen.txt')]; Object.defineProperty(file, 'files', { value: selected }); document.body.append(editor, file); editor.focus(); editor.setSelectionRange(2, 5); const beforeNavigate = vi.fn((event: Event) => event.preventDefault()); window.addEventListener('gdp:before-navigate', beforeNavigate);
    try {
      editor.dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true })); await render(); expect(document.activeElement).toBe(editor); expect(editor.selectionStart).toBe(2); expect(editor.selectionEnd).toBe(5); await click('진단 새로고침'); await click('진단 닫기'); expect(close).toHaveBeenCalledOnce(); expect(editor.value).toBe('001 체력  한글 입력'); expect(file.files).toBe(selected); expect(beforeNavigate).not.toHaveBeenCalled(); expect(mock.mock.calls.every(([url]) => /\/diagnostics(?:\?|$)/.test(url))).toBe(true);
    } finally { editor.remove(); file.remove(); window.removeEventListener('gdp:before-navigate', beforeNavigate); }
  });
  it('keeps the toolbar opener from blurring an IME editor and dispatches only the open event', async () => {
    const editor = document.createElement('textarea'); editor.value = '작성 중'; document.body.append(editor); editor.focus(); const opened = vi.fn(); window.addEventListener(diagnosticsOpenEvent, opened);
    try {
      await act(async () => root.render(createElement(ProjectDiagnosticsTrigger, { scope, projectName: '현재 자료' }))); const trigger = button('프로젝트 진단'); const mouse = new MouseEvent('mousedown', { bubbles: true, cancelable: true }); trigger.dispatchEvent(mouse); expect(mouse.defaultPrevented).toBe(true); expect(document.activeElement).toBe(editor); await act(async () => trigger.click()); expect(opened).toHaveBeenCalledOnce(); expect(editor.value).toBe('작성 중');
    } finally { window.removeEventListener(diagnosticsOpenEvent, opened); editor.remove(); }
  });
  it('renders relative source issues and local-looking strings as text without active HTML', async () => {
    const value = diagnosticsView(); value.git.branch = '<img src=x onerror=attack()>'; value.source.issues = [{ path: 'docs/<img src=x onerror=attack()>.md', code: 'source_invalid' }]; stubProjectFetch(vi.fn(async () => response(value))); await render(); expect(container.textContent).toContain('<img src=x'); expect(container.querySelector('img, script, iframe, textarea, [contenteditable]')).toBeNull();
  });
  it('downloads a separate allowlisted JSON only after selection and releases its URL on unmount', async () => {
    const mock = fetcher(); await render(); expect(createUrl).not.toHaveBeenCalled(); await click('진단 JSON 내보내기'); expect(mock.mock.calls.map(([url]) => url)).toEqual(['/api/v1/projects/proj_diagnostics/diagnostics', '/api/v1/projects/proj_diagnostics/diagnostics/export']); expect(createUrl).toHaveBeenCalledOnce(); expect(HTMLAnchorElement.prototype.click).toHaveBeenCalledOnce(); expect(document.querySelector('a[download]')).toBeNull(); expect(container.textContent).toContain('다운로드를 요청했습니다');
    const blob = createUrl.mock.calls[0][0] as Blob; const json = await new Promise<string>((resolve, reject) => { const reader = new FileReader(); reader.onload = () => resolve(String(reader.result)); reader.onerror = reject; reader.readAsText(blob); }); expect(json).toContain(scope.projectId); expect(json).toContain('a'.repeat(40)); expect(json).not.toContain('feature-private-branch'); expect(json).not.toContain('private-broken');
    await act(async () => root.render(null)); expect(revokeUrl).toHaveBeenCalledWith('blob:safe-diagnostics');
  });
  it('rejects a screen DTO or secret-bearing malformed export without creating any downloadable file', async () => {
    stubProjectFetch(vi.fn(async () => response(diagnosticsView()))); await render(); await click('진단 JSON 내보내기'); expect(createUrl).not.toHaveBeenCalled(); expect(container.textContent).toContain('안전한 형식을 확인하지 못했습니다');
  });
  it.each([401, 403, 404])('clears every old observation on HTTP %s and hides raw errors', async status => {
    let reads = 0; stubProjectFetch(vi.fn(async () => ++reads === 1 ? response(diagnosticsView()) : response({ detail: { message: '/private/path secret-token' } }, status))); await render(); expect(container.textContent).toContain('a'.repeat(40)); await click('진단 새로고침'); expect(container.querySelector('[data-project-diagnostics]')).toBeNull(); expect(container.textContent).not.toContain('feature-private-branch'); expect(container.textContent).not.toContain('secret-token'); expect(container.textContent).toContain('읽기 권한이나 위치');
  });
  it('clears displayed diagnostics on export access denial without touching current sibling input', async () => {
    stubProjectFetch(vi.fn(async (url: string) => /\/export(?:\?|$)/.test(url) ? response({ detail: { message: 'raw error token' } }, 403) : response(diagnosticsView()))); const editor = document.createElement('textarea'); editor.value = 'unknown ACK 이후 입력'; document.body.append(editor);
    try { await render(); await click('진단 JSON 내보내기'); expect(container.querySelector('[data-project-diagnostics]')).toBeNull(); expect(container.textContent).not.toContain('raw error token'); expect(editor.value).toBe('unknown ACK 이후 입력'); expect(createUrl).not.toHaveBeenCalled(); } finally { editor.remove(); }
  });
  it('revokes on matching permission events, aborts in-flight export and ignores its late successful response', async () => {
    let deliver: ((value: Response) => void) | undefined; let signal: AbortSignal | undefined; stubProjectFetch(vi.fn((url: string, options: RequestInit) => /\/export(?:\?|$)/.test(url) ? new Promise<Response>(resolve => { deliver = resolve; signal = options.signal as AbortSignal; }) : Promise.resolve(response(diagnosticsView())))); await render(); await click('진단 JSON 내보내기'); await act(async () => notifyHistoryReadDenied({ ...scope, projectId: 'proj_other' }, new ApiError('other', 403))); expect(container.querySelector('[data-project-diagnostics]')).not.toBeNull(); await act(async () => notifyHistoryReadDenied(scope, new ApiError('private error', 403))); expect(signal?.aborted).toBe(true); expect(container.querySelector('[data-project-diagnostics]')).toBeNull(); await act(async () => deliver!(response(diagnosticsExport()))); expect(createUrl).not.toHaveBeenCalled();
  });
  it('aborts old scope reads and suppresses late successes and late access errors under a new scope', async () => {
    let deliver: ((value: Response) => void) | undefined; let signal: AbortSignal | undefined; const next = { ...scope, projectId: 'proj_next' }; stubProjectFetch(vi.fn((url: string, options: RequestInit) => url.includes('proj_next') ? Promise.resolve(response(diagnosticsView({ project_id: next.projectId }))) : new Promise<Response>(resolve => { deliver = resolve; signal = options.signal as AbortSignal; }))); await render(); await act(async () => root.render(createElement(ProjectDiagnosticsPanel, { scope: next, onClose: close }))); expect(signal?.aborted).toBe(true); expect(container.querySelector('[data-project-diagnostics]')?.getAttribute('data-project-diagnostics')).toBe(next.projectId); await act(async () => deliver!(response({ detail: { message: 'old raw denial' } }, 403))); expect(container.querySelector('[data-project-diagnostics]')?.getAttribute('data-project-diagnostics')).toBe(next.projectId); expect(container.textContent).not.toContain('old raw denial');
  });
  it('aborts and suppresses every late request after the overlay closes, including Strict Mode cleanup', async () => {
    const deliver: ((value: Response) => void)[] = []; const signals: AbortSignal[] = []; stubProjectFetch(vi.fn((_url: string, options: RequestInit) => new Promise<Response>(resolve => { deliver.push(resolve); signals.push(options.signal as AbortSignal); }))); await render(true); await act(async () => root.render(null)); expect(signals.every(signal => signal.aborted)).toBe(true); await act(async () => { for (const resolve of deliver) resolve(response(diagnosticsView())); }); expect(container.textContent).toBe(''); expect(createUrl).not.toHaveBeenCalled();
  });
});
