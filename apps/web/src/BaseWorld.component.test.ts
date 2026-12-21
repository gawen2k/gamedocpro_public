import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { baseWorldMarkdownLink } from './baseWorld';
import BaseWorldSection from './BaseWorldSection';
import BaseWorldSettings from './BaseWorldSettings';

const baseId = `proj_${'2'.repeat(32)}`; const digest = 'a'.repeat(64);
const scope = { projectId: `proj_${'1'.repeat(32)}` };
const doc = { id: 'doc_world', kind: 'doc', title: '세계관과 악업', module: 'lore', status: 'draft', tags: [], aliases: [], sheet_id: null, digest };
const linked = { digest, link: { project_id: baseId, modules: ['lore'] }, state: 'available', name: 'Kill the World', resources: [doc], missing_modules: [] };
const unlinked = { ...linked, link: null, state: 'none', name: null, resources: [] };
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
let container: HTMLDivElement; let root: Root;
beforeEach(() => { vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true); container = document.createElement('div'); document.body.append(container); root = createRoot(container); });
afterEach(async () => { await act(async () => root.unmount()); container.remove(); vi.unstubAllGlobals(); });
const settle = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 15)); });
const section = async (query = '', onOpen = vi.fn(event => event.preventDefault())) => {
  await act(async () => root.render(createElement(BaseWorldSection, { scope, query, refreshKey: null, onOpen }))); await settle(); return onOpen;
};

describe('base world tree area', () => {
  it('shows nothing without a link', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => json(unlinked))); await section();
    expect(container.innerHTML).toBe('');
  });
  it('lists the linked modules, opens them in their own project and copies a project link', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal('navigator', { clipboard: { writeText } });
    vi.stubGlobal('fetch', vi.fn(async () => json(linked)));
    const onOpen = await section();
    expect(container.querySelector('h2')?.textContent).toContain('기반 세계관 · Kill the World');
    const link = container.querySelector('a')!;
    expect(link.getAttribute('href')).toBe(`/p/${baseId}/docs/doc_world`);
    await act(async () => link.click());
    expect(onOpen).toHaveBeenCalledWith(expect.anything(), `/p/${baseId}/docs/doc_world`);
    await act(async () => container.querySelector<HTMLButtonElement>('button[aria-label="세계관과 악업 링크 복사"]')!.click());
    expect(writeText).toHaveBeenCalledWith(`[세계관과 악업](gd://project/${baseId}/doc/doc_world)`);
    await section('없는 제목'); expect(container.querySelector('a')).toBeNull();
  });
  it('explains a project the viewer cannot open without naming it', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => json({ ...linked, state: 'inaccessible', name: null, resources: [] }))); await section();
    expect(container.textContent).toContain('볼 수 없습니다'); expect(container.querySelector('a')).toBeNull();
  });
  it('escapes brackets in a copied title', () => {
    expect(baseWorldMarkdownLink(baseId, { id: 'doc_a', kind: 'doc', title: '[확정] 세계' })).toBe(`[\\[확정\\] 세계](gd://project/${baseId}/doc/doc_a)`);
  });
});

describe('base world settings', () => {
  function server(start: object) {
    let current: object = start;
    const mock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes('/base-world')) {
        if (init?.method !== 'PUT') return json(current);
        const { base } = JSON.parse(String(init.body)); current = base ? { ...linked, link: base } : unlinked;
        return json({ saved: true, committed: false, operation_id: 'op_base' });
      }
      if (url.includes('/structure')) return json({ generation: 1, manifest_digest: digest, module: null, modules: ['lore', 'tech'].map(module => ({ module, counts: { doc: 1, sheet: 0, asset: 0, view: 0 } })), resources: [], relations: [], relations_state: 'complete', relations_issue: null, coverage: {} });
      if (/\/projects(?:\?|$)/.test(url)) return json({ items: [{ id: scope.projectId, name: '미궁 도시', availability: 'available' }, { id: baseId, name: 'Kill the World', availability: 'available' }] });
      return json({ token: 'base-session' });
    });
    vi.stubGlobal('fetch', mock); return mock;
  }
  const button = (text: string) => [...container.querySelectorAll<HTMLButtonElement>('button')].find(item => item.textContent === text)!;
  const puts = (mock: ReturnType<typeof server>) => mock.mock.calls.filter(([, init]) => init?.method === 'PUT').map(([, init]) => JSON.parse(String(init!.body)));

  it('links a chosen project and modules, then removes the link', async () => {
    const mock = server(unlinked);
    await act(async () => root.render(createElement(BaseWorldSettings, { scope, navigate: vi.fn() }))); await settle();
    expect(button('연결하기').disabled).toBe(true);
    await act(async () => container.querySelector<HTMLButtonElement>('.choice-menu-toggle')!.click());
    expect([...container.querySelectorAll('[role="option"]')].map(item => item.textContent)).toEqual(['Kill the World']);
    await act(async () => container.querySelector<HTMLButtonElement>('[role="option"]')!.click()); await settle();
    await act(async () => button('lore').click());
    expect(button('lore').getAttribute('aria-pressed')).toBe('true'); expect(button('연결하기').disabled).toBe(false);
    await act(async () => button('연결하기').click()); await settle();
    expect(puts(mock)[0]).toMatchObject({ base: { project_id: baseId, modules: ['lore'] }, expected_digest: digest });
    expect(container.textContent).toContain('‘Kill the World’의 lore 모듈을 함께 봅니다.'); expect(container.textContent).toContain('변경 사항 열기');
    await act(async () => button('연결 해제').click()); await settle();
    expect(puts(mock)[1].base).toBeNull(); expect(container.textContent).toContain('연결된 프로젝트가 없습니다.');
  });
});
