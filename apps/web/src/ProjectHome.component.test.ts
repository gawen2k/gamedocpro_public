import { act, createElement, createRef } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ProjectHomeBar, ProjectHomeContent, refreshesHome, useProjectHome, type ProjectHomeData } from './ProjectHome';
import { projectRequest, projectWrittenEvent, type Project } from './project';
import { settingsOpenEvent } from './settingsDialog';
vi.mock('./LocalPlanningTokens', () => ({ default: () => createElement('div', { 'data-testid': 'local-tokens' }, '로컬 MCP 연결') }));

const base = { id: 'proj_home', name: '별빛 원정대', description: '협동 로그라이트', created_at: '2026-11-20T00:00:00Z', last_opened_at: '2026-11-26T00:00:00Z', availability: 'available', saved: true, has_git_history: true, synced: false } as const;
const local = { ...base, local_path: '/tmp/proj' } as unknown as Project;
const doc = (id: string, title: string, status: string, modified_state = 'committed', modified_at: string | null = '2026-11-25T23:00:00Z') => ({ id, kind: 'doc', title, status, module: 'combat', tags: [], digest: 'a'.repeat(64), modified_at, commit_oid: modified_at ? 'b'.repeat(40) : null, modified_state, first_saved_at: null, last_saved_at: null, created_at: null, created_commit_oid: null, created_state: 'unknown', period_changes: null });
function data(patch: Partial<ProjectHomeData> = {}): ProjectHomeData {
  const none = () => ({ state: 'ready' as const, value: { items: [], total: 0 } });
  return { docs: { state: 'ready', value: { items: [], total: 0, historyComplete: true } }, sheets: none(), assets: none(), git: { saved: true, committed: true, synced: false, pending_count: 0 } as ProjectHomeData['git'], gitError: false, reload: vi.fn(), ...patch };
}
let container: HTMLDivElement; let root: Root;
beforeEach(() => { vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true); container = document.createElement('div'); document.body.append(container); root = createRoot(container); });
afterEach(async () => { await act(async () => root.unmount()); container.remove(); vi.unstubAllGlobals(); });
const content = (project: Project, value: ProjectHomeData) => act(async () => root.render(createElement(ProjectHomeContent, { project, data: value, navigate: vi.fn(), headingRef: createRef<HTMLHeadingElement>() })));

describe('project home', () => {
  it('moves the offline contributor name and MCP tokens to the project settings popup', async () => {
    const opened = vi.fn(); window.addEventListener(settingsOpenEvent, opened);
    try {
      await content(local, data({ sheets: { state: 'ready', value: { items: [], total: 1 } } }));
      expect(container.querySelector('#local-contributor-name')).toBeNull(); expect(container.querySelector('[data-testid="local-tokens"]')).toBeNull();
      await act(async () => [...container.querySelectorAll<HTMLButtonElement>('button')].find(item => item.textContent === '프로젝트 설정 열기')!.click());
      expect((opened.mock.calls[0][0] as CustomEvent).detail).toEqual({ kind: 'project', projectId: 'proj_home', projectName: '별빛 원정대' });
    } finally { window.removeEventListener(settingsOpenEvent, opened); }
  });
  it('shows the start checklist for an empty project instead of resource cards', async () => {
    await content(local, data());
    expect(container.querySelector('#project-home-start-heading')?.textContent).toBe('시작하기');
    expect(container.querySelector('#project-home-docs')).toBeNull();
    expect(container.textContent).toContain('외부 AI 연결'); expect([...container.querySelectorAll('button')].some(item => item.textContent === '토큰 발급')).toBe(true);
  });
  it('lists recent documents with status, change time and links, and counts sheets and media', async () => {
    vi.useFakeTimers({ toFake: ['Date'] }); vi.setSystemTime(new Date('2026-11-26T01:00:00Z'));
    const items = [doc('doc_p', '상점 규칙', 'idea', 'pending', null), doc('doc_x', '맵 이벤트', 'draft', 'external', '2026-11-24T00:00:00Z'), doc('doc_a', '전투 시스템 개요', 'draft'), doc('doc_b', '보스 패턴', 'review', 'unknown', null)];
    await content(local, data({ docs: { state: 'ready', value: { items, total: 9, historyComplete: true } } as ProjectHomeData['docs'], sheets: { state: 'ready', value: { items: [], total: 3 } }, assets: { state: 'ready', value: { items: [], total: 12 } } }));
    vi.useRealTimers();
    expect(container.querySelector('#project-home-docs')!.textContent).toContain('최근 문서9개');
    const links = [...container.querySelectorAll<HTMLAnchorElement>('[aria-labelledby="project-home-docs"] .project-home-list a')];
    expect(links.map(link => link.querySelector('.project-home-changed')?.textContent ?? null)).toEqual(['커밋 전', '외부 변경', '2시간 전 수정', null]);
    expect(links[2].querySelector('time')!.getAttribute('dateTime')).toBe('2026-11-25T23:00:00Z');
    expect(links.map(link => link.textContent)).toEqual(expect.arrayContaining([expect.stringContaining('전투 시스템 개요초안'), expect.stringContaining('보스 패턴검토 중')]));
    expect(links[0].getAttribute('href')).toContain('doc_p');
    expect(container.querySelector('.project-home-stats')?.textContent).toBe('3시트12미디어');
    expect(container.querySelector('#project-home-start-heading')).toBeNull();
  });
  it('shows no review queue or planning record cards', async () => {
    await content(local, data({ docs: { state: 'ready', value: { items: [doc('doc_a', '전투 시스템 개요', 'draft')], total: 1, historyComplete: true } } as ProjectHomeData['docs'] }));
    expect(container.querySelector('#project-home-reviews, #project-home-captures')).toBeNull();
    expect(container.textContent).not.toContain('검토 대기'); expect(container.textContent).not.toContain('기획 기록');
  });
  it('keeps management actions behind one menu without the new-project restore entry', async () => {
    await act(async () => root.render(createElement(ProjectHomeBar, { project: local, data: data(), navigate: vi.fn() })));
    expect(container.querySelector('.project-home-crumb')!.textContent).toBe('별빛 원정대/프로젝트 정보');
    await act(async () => container.querySelector<HTMLButtonElement>('button[aria-label="작업 메뉴"]')!.click());
    const items = [...container.querySelectorAll('.chrome-menu button')].map(item => item.textContent);
    expect(items).toEqual(['MD 가져오기', 'CSV/TSV 가져오기', '프로젝트 전체 백업', 'AI 도우미', '프로젝트 진단', '프로젝트 설정', '시스템 설정']);
  });
});

describe('project home live refresh', () => {
  function server(state: { sheets: number; fail?: boolean }) {
    const seen: string[] = [];
    const fetcher = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input); seen.push(`${init?.method ?? 'GET'} ${url}`);
      const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
      if (url.includes('/local-session')) return json({ token: 'tok' });
      if (state.fail && init?.method !== 'POST') return json({ detail: { message: 'down' } }, 503);
      if (url.includes('/resources/recent')) return json({ items: [], coverage: { total: 0, history_complete: true } });
      if (url.includes('/resources') && url.includes('kind=sheet')) return json({ items: [], total: state.sheets });
      if (url.includes('/resources')) return json({ items: [], total: 0 });
      if (url.includes('/git/status')) return json({ generation: 1, pending_count: 0, saved: true, committed: true, synced: false, head: 'c'.repeat(40), recovery_required: false, reconciliation_required: false, external_changes: [], initial_dirty_paths: [] });
      if (state.fail) return json({ detail: { message: 'down' } }, 503);
      return json({ ok: true });
    });
    vi.stubGlobal('fetch', fetcher); return seen;
  }
  let latest: ProjectHomeData | null = null; const states: string[] = [];
  function Probe({ project }: { project: Project }) { latest = useProjectHome(project); states.push(latest.sheets.state); return null; }
  const settle = () => act(async () => { await new Promise(resolve => window.setTimeout(resolve, 300)); });
  const sheetReads = (seen: string[]) => seen.filter(line => /\/resources(?:\?|$)/.test(line) && line.includes('kind=sheet')).length;

  it('announces a successful project write but not a read or a failed write', async () => {
    const heard: unknown[] = []; const listen = (event: Event) => heard.push((event as CustomEvent).detail); window.addEventListener(projectWrittenEvent, listen);
    try {
      server({ sheets: 0 });
      await projectRequest('/projects/proj_home/resources?limit=4');
      await projectRequest('/projects/proj_home/git/commit', { body: {} });
      expect(heard).toEqual([{ projectId: 'proj_home', path: '/git/commit' }]);
      server({ sheets: 0, fail: true });
      await expect(projectRequest('/projects/proj_home/git/commit', { body: {} })).rejects.toThrow();
      expect(heard).toHaveLength(1);
    } finally { window.removeEventListener(projectWrittenEvent, listen); }
  });
  it('refreshes the cards in place after a write to the same project only', async () => {
    const state = { sheets: 2 }; const seen = server(state); states.length = 0;
    await act(async () => root.render(createElement(Probe, { project: local }))); await settle();
    expect(latest!.sheets).toMatchObject({ state: 'ready', value: { total: 2 } });
    const before = sheetReads(seen); states.length = 0;
    state.sheets = 1;
    await act(async () => { window.dispatchEvent(new CustomEvent(projectWrittenEvent, { detail: { projectId: 'proj_other', path: '/documents/doc_a/blocks' } })); }); await settle();
    expect(sheetReads(seen)).toBe(before);
    await act(async () => { window.dispatchEvent(new CustomEvent(projectWrittenEvent, { detail: { projectId: 'proj_home', path: '/sheets/sheet_a/rows' } })); }); await settle();
    expect(sheetReads(seen)).toBe(before + 1);
    expect(latest!.sheets).toMatchObject({ state: 'ready', value: { total: 1 } });
    expect(states).not.toContain('loading');
  });
  it('refreshes only for writes that can change a card, not for searches sent as POST', async () => {
    for (const path of ['/documents/doc_a/blocks', '/sheets/sheet_a/rows', '/assets/asset_a/description', '/views/view_a', '/document-imports/di_a/apply', '/sheet-imports/si_a/apply', '/git/commit']) expect(refreshesHome(path), path).toBe(true);
    for (const path of ['/search', '/git/flush', '/resolve', '/git-messages/search', '/local-handoffs', '/chat/requests', '/proposals/prop_a/apply']) expect(refreshesHome(path), path).toBe(false);
    const state = { sheets: 2 }; const seen = server(state);
    await act(async () => root.render(createElement(Probe, { project: local }))); await settle();
    const before = sheetReads(seen);
    await act(async () => { window.dispatchEvent(new CustomEvent(projectWrittenEvent, { detail: { projectId: 'proj_home', path: '/search' } })); }); await settle();
    expect(sheetReads(seen)).toBe(before);
  });
  it('keeps the last cards when a live refresh fails', async () => {
    const state = { sheets: 3, fail: false }; server(state);
    await act(async () => root.render(createElement(Probe, { project: local }))); await settle();
    state.fail = true;
    await act(async () => { window.dispatchEvent(new CustomEvent(projectWrittenEvent, { detail: { projectId: 'proj_home', path: '/git/commit' } })); }); await settle();
    expect(latest!.sheets).toMatchObject({ state: 'ready', value: { total: 3 } }); expect(latest!.gitError).toBe(false);
  });
});
