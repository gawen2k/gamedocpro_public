import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import LocalMcpOverview, { localMcpProjectLimit } from './LocalMcpOverview';

let container: HTMLDivElement; let root: Root;
const navigate = vi.fn();
const response = (value: unknown, status = 200) => new Response(JSON.stringify(value), { status, headers: { 'Content-Type': 'application/json' } });
const project = (id: string, name: string) => ({ id, name, description: '', created_at: '2026-11-25T01:00:00Z', availability: 'available' });
const token = (id: string, name: string) => ({ id, name, scope: 'write', last_used_at: null, created_at: '2026-11-25T01:00:00Z' });
beforeEach(() => { vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true); navigate.mockClear(); container = document.createElement('div'); document.body.append(container); root = createRoot(container); });
afterEach(async () => { await act(async () => root.unmount()); container.remove(); vi.unstubAllGlobals(); });
const settle = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 20)); });
function fetcher(options: { projects?: unknown[]; tokens?: (id: string) => Response } = {}) {
  const mock = vi.fn(async (url: string, _init?: RequestInit) => {
    if (url === '/api/v1/local-session') return response({ token: 'local-overview' });
    if (url === '/api/v1/projects') return response({ items: options.projects ?? [] });
    const match = /\/api\/v1\/projects\/([^/]+)\/planning\/local\/tokens$/.exec(url);
    if (match) return options.tokens?.(decodeURIComponent(match[1])) ?? response({ items: [] });
    return response({ detail: 'unexpected' }, 404);
  }); vi.stubGlobal('fetch', mock); return mock;
}
async function render() { await act(async () => root.render(createElement(LocalMcpOverview, { navigate }))); await settle(); }

describe('local MCP overview', () => {
  it('lists projects with their token counts and opens the project page through navigation', async () => {
    const mock = fetcher({ projects: [project('proj_star', '별빛 원정대'), project('proj_red', '붉은 왕좌')],
      tokens: id => response({ items: id === 'proj_star' ? [token('tok_1', 'Claude Desktop')] : [] }) });
    await render();
    const rows = [...container.querySelectorAll('.settings-local-projects li')];
    expect(rows.map(row => row.querySelector('strong')?.textContent)).toEqual(['별빛 원정대', '붉은 왕좌']);
    expect(rows[0].textContent).toContain('토큰 1개 · Claude Desktop'); expect(rows[1].textContent).toContain('발급한 토큰 없음');
    const links = rows.map(row => row.querySelector('a')!);
    expect(links.map(link => link.textContent?.replace(/\s*→$/, ''))).toEqual(['토큰 관리', '토큰 발급']);
    expect(links[1].getAttribute('href')).toBe('/p/proj_red');
    await act(async () => links[1].click()); expect(navigate).toHaveBeenCalledWith('/p/proj_red');
    // Read-only: only GET requests, no token is issued or revoked from settings.
    expect(mock.mock.calls.every(([, init]) => !init?.method || init.method === 'GET')).toBe(true);
  });
  it('keeps other projects when one token list fails and reports that row', async () => {
    fetcher({ projects: [project('proj_a', 'A'), project('proj_b', 'B')], tokens: id => id === 'proj_b' ? response({ detail: { code: 'denied', message: '권한 없음' } }, 403) : response({ items: [token('tok_a', '도구')] }) });
    await render();
    const rows = [...container.querySelectorAll('.settings-local-projects li')];
    expect(rows[0].textContent).toContain('토큰 1개'); expect(rows[1].textContent).toContain('토큰을 확인하지 못했습니다');
  });
  it('reads at most the limit of projects and says how many are not shown', async () => {
    const many = Array.from({ length: localMcpProjectLimit + 3 }, (_, index) => project(`proj_${index}`, `프로젝트 ${index}`));
    const mock = fetcher({ projects: many }); await render();
    expect(container.querySelectorAll('.settings-local-projects li')).toHaveLength(localMcpProjectLimit);
    expect(mock.mock.calls.filter(([url]) => String(url).endsWith('/planning/local/tokens'))).toHaveLength(localMcpProjectLimit);
    expect(container.textContent).toContain(`프로젝트 ${localMcpProjectLimit + 3}개 중 ${localMcpProjectLimit}개를 표시합니다.`);
  });
  it('explains an empty list', async () => {
    fetcher({ projects: [] }); await render();
    expect(container.textContent).toContain('아직 프로젝트가 없습니다.');
  });
});
