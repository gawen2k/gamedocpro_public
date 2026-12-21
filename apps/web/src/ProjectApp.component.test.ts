import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { webcrypto } from 'node:crypto';
import ProjectApp from './ProjectApp';
import { clearDraft, newDraft, saveDraft } from './project';

const response = (value: unknown, status = 200) => new Response(JSON.stringify(value), { status });
let root: Root; let container: HTMLDivElement;

beforeEach(() => {
  localStorage.clear(); sessionStorage.clear(); clearDraft(); navigate.mockClear();
  vi.stubGlobal('crypto', webcrypto); vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  container = document.createElement('div'); document.body.append(container); root = createRoot(container);
});
afterEach(async () => { await act(async () => root.unmount()); container.remove(); clearDraft(); localStorage.clear(); sessionStorage.clear(); vi.restoreAllMocks(); vi.unstubAllGlobals(); });

function stubServer(fail = false) {
  const writes: RequestInit[] = [];
  const fetcher = vi.fn(async (url: string, options: RequestInit = {}) => {
    if (url.endsWith('/config')) return response({ default_parent: '/approved' });
    if (url.includes('/local-session')) return response({ token: 'local-session-token' });
    if (url.endsWith('/projects')) { writes.push(options); return fail ? response({ detail: { message: '폴더를 만들 수 없습니다.' } }, 409) : response({ id: 'created_project' }); }
    throw new Error(`Unexpected request ${url}`);
  });
  vi.stubGlobal('fetch', fetcher);
  return { fetcher, writes };
}
const navigate = vi.fn();
const renderNewProject = () => act(async () => root.render(createElement(ProjectApp, { path: '/projects/new', navigate })));
const pathField = () => container.querySelector<HTMLInputElement>('input[maxlength="4096"]')!;
const submit = () => act(async () => { container.querySelector('.setup-panel')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true })); });
async function typeName(value: string) {
  const field = container.querySelector<HTMLInputElement>('input[maxlength="80"]')!;
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(field, value);
    field.dispatchEvent(new Event('input', { bubbles: true })); field.blur();
  });
}

describe('new project form', () => {
  it('asks for a name and a folder on one screen and creates the project there', async () => {
    const { fetcher, writes } = stubServer(); await renderNewProject();
    expect(pathField().value).toBe('/approved');
    await typeName('새 게임'); await submit();
    expect(writes).toHaveLength(1);
    expect(JSON.parse(String(writes[0].body))).toEqual({ name: '새 게임', description: '', parent_path: '/approved', folder_name: '새-게임' });
    expect(new Headers(writes[0].headers).get('Idempotency-Key')).toBeTruthy();
    expect(navigate).toHaveBeenCalledWith('/p/created_project/docs');
    expect(fetcher.mock.calls.map(([url]) => url)).toEqual(expect.arrayContaining(['/api/v1/config', '/api/v1/projects']));
  });
  it('keeps the folder a draft already chose instead of the default one', async () => {
    saveDraft({ ...newDraft(), name: '보관한 초안', parent: '/chosen', folder: 'draft' }); stubServer(); await renderNewProject();
    expect(pathField().value).toBe('/chosen'); expect(container.querySelector<HTMLInputElement>('input[maxlength="80"]')!.value).toBe('보관한 초안');
  });
  it('shows a refused folder and keeps the input', async () => {
    stubServer(true); await renderNewProject(); await typeName('새 게임'); await submit();
    expect(container.querySelector('[role="alert"]')!.textContent).toContain('폴더를 만들 수 없습니다.');
    expect(container.querySelector<HTMLInputElement>('input[maxlength="80"]')!.value).toBe('새 게임'); expect(navigate).not.toHaveBeenCalled();
  });
});
