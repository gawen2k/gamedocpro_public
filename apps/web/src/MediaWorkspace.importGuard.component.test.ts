import { act, createElement, Fragment } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import MediaWorkspace from './MediaWorkspace';
import ProjectBackupTrigger from './ProjectBackupTrigger';
import { projectRestoreOpenEvent } from './projectBackup';
import { checkSheetImportWrite } from './sheetImport';
vi.mock('./MediaBlock', () => ({ MediaAssetCard: () => null, MediaUploadForm: ({ onStateChange }: { onStateChange: (dirty: boolean, busy: boolean) => void }) => createElement('section', null, createElement('input', { type: 'file', 'aria-label': '가드 테스트 선택 파일', onChange: () => onStateChange(true, false) }), createElement('textarea', { 'aria-label': '가드 테스트 캡션', onInput: () => onStateChange(true, false) }), createElement('button', { onClick: () => onStateChange(true, true) }, '가드 테스트 미확인 업로드')) }));
const scope = { projectId: 'proj_media' }; const route = { ...scope, assetId: null };
let container: HTMLDivElement; let root: Root;
beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true); container = document.createElement('div'); document.body.append(container); root = createRoot(container);
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    const value = url.includes('/local-session') ? { token: 'media-session' } : /\/resources(?:\?|$)/.test(url) ? { items: [], total: 0, limit: 100, offset: 0, digest: 'a'.repeat(64), diagnostics: [] } : /\/git\/status(?:\?|$)/.test(url) ? { saved: true, committed: true, synced: false, pending_count: 0, recovery_required: false, reconciliation_required: false } : { id: scope.projectId, name: '미디어 프로젝트' };
    return new Response(JSON.stringify(value), { headers: { 'Content-Type': 'application/json' } });
  }));
});
afterEach(async () => { await act(async () => root.unmount()); container.remove(); vi.unstubAllGlobals(); });
async function render() { await act(async () => root.render(createElement(MediaWorkspace, { route, navigate: vi.fn() }))); }
function button(name: string) { return [...container.querySelectorAll<HTMLButtonElement>('button')].find(item => item.textContent === name)!; }
async function check() { let allowed = true; await act(async () => { allowed = checkSheetImportWrite(scope, null); }); return allowed; }
describe('new sheet import respects the media parent', () => {
  it('opens restore beside the media workspace and keeps the selected File/caption and unknown upload guard', async () => { await act(async () => root.render(createElement(Fragment, null, createElement(MediaWorkspace, { route, navigate: vi.fn() }), createElement(ProjectBackupTrigger, { scope })))); await act(async () => button('미디어 추가').click()); const file = container.querySelector<HTMLInputElement>('[aria-label="가드 테스트 선택 파일"]')!; const caption = container.querySelector<HTMLTextAreaElement>('[aria-label="가드 테스트 캡션"]')!; const files = [new File(['media'], '복원옆선택.png')]; await act(async () => { Object.defineProperty(file, 'files', { value: files }); file.dispatchEvent(new Event('change', { bubbles: true })); caption.value = '복원 중 유지할 설명'; caption.dispatchEvent(new Event('input', { bubbles: true })); button('가드 테스트 미확인 업로드').click(); }); const opened = vi.fn(); window.addEventListener(projectRestoreOpenEvent, opened); try { const trigger = button('백업에서 복원'); const press = new MouseEvent('mousedown', { bubbles: true, cancelable: true }); trigger.dispatchEvent(press); expect(press.defaultPrevented).toBe(true); expect(trigger.classList.contains('click-outside-ignore')).toBe(true); await act(async () => trigger.click()); expect(opened).toHaveBeenCalledOnce(); expect(file.files).toBe(files); expect(caption.value).toBe('복원 중 유지할 설명'); expect(await check()).toBe(false); } finally { window.removeEventListener(projectRestoreOpenEvent, opened); } });

  it('allows a clean media workspace and blocks unchanged native composition without consuming it', async () => { await render(); expect(await check()).toBe(true); await act(async () => window.dispatchEvent(new CompositionEvent('compositionstart'))); expect(await check()).toBe(false); expect(checkSheetImportWrite({ ...scope, projectId: 'proj_other' }, null)).toBe(true); await act(async () => window.dispatchEvent(new CompositionEvent('compositionend'))); expect(await check()).toBe(true); });
  it('blocks while the media upload form is open and preserves the same selected file and caption', async () => { await render(); await act(async () => button('미디어 추가').click()); const file = container.querySelector<HTMLInputElement>('[aria-label="가드 테스트 선택 파일"]')!; const caption = container.querySelector<HTMLTextAreaElement>('[aria-label="가드 테스트 캡션"]')!; const files = [new File(['media'], '보존할 파일.png')]; await act(async () => { Object.defineProperty(file, 'files', { value: files }); file.dispatchEvent(new Event('change', { bubbles: true })); caption.value = '남길 설명 001'; caption.dispatchEvent(new Event('input', { bubbles: true })); }); expect(await check()).toBe(false); expect(container.querySelector('[aria-label="가드 테스트 선택 파일"]')).toBe(file); expect(file.files).toBe(files); expect(caption.value).toBe('남길 설명 001'); });
  it('keeps the unknown upload state blocked and removes its project guard on unmount', async () => { await render(); await act(async () => button('미디어 추가').click()); await act(async () => button('가드 테스트 미확인 업로드').click()); expect(await check()).toBe(false); await act(async () => root.render(null)); expect(checkSheetImportWrite(scope, null)).toBe(true); });
});

describe('media workspace layout', () => {
  it('lists saved media as links instead of the empty welcome and keeps the shared top bar and panel', async () => {
    const item = { id: 'asset_one', kind: 'asset', title: 'frost-giant.png', module: 'combat', summary: '서리 거인 컨셉', status: 'draft', aliases: [], digest: 'b'.repeat(64), path: 'assets/a.json', related_ids: [], tags: [] };
    const original = globalThis.fetch;
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => /\/resources(?:\?|$)/.test(url) ? new Response(JSON.stringify({ items: [item], total: 1, limit: 100, offset: 0, digest: 'a'.repeat(64), diagnostics: [] }), { headers: { 'Content-Type': 'application/json' } }) : original(url, init)));
    await render();
    const gallery = container.querySelector('[aria-label="미디어 목록"]')!;
    expect(gallery.querySelector('h1')?.textContent).toBe('미디어 1개');
    const link = gallery.querySelector<HTMLAnchorElement>('a')!;
    expect(link.getAttribute('href')).toContain('asset_one'); expect(link.textContent).toContain('서리 거인 컨셉');
    expect(container.textContent).not.toContain('기획의 분위기를 함께 보존하세요.');
    expect(container.querySelector('[aria-label="저장과 Git 상태"]')).toBeNull();
    expect([...container.querySelectorAll('.doc-panel [role="tab"]')].map(tab => tab.textContent)).toEqual(['자료']);
    // Project management lives in the project settings tab, not in a top bar menu.
    expect(container.querySelector('.doc-topbar-manage')).toBeNull();
  });
});

