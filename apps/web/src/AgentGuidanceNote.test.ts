import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import AgentGuidanceNote, { agentGuidancePath, applyAgentGuidanceHead, fallbackAgentGuidance, rebaseLocalOrigin } from './AgentGuidanceNote';

const api = 'http://127.0.0.1:28781';
const local = {
  environment: 'local' as const, environment_label: '로컬', origin: window.location.origin, mcp_url: window.location.origin + '/api/v1/planning/local/mcp',
  mcp_server: 'gamedocpro-local', mcp_title: 'GameDocPro (로컬)',
  guidance: `이 화면은 GameDocPro 로컬 환경(${window.location.origin})입니다. AI 에이전트는 문서·시트를 바꿀 때 이 화면을 조작하지 말고 연결된 GameDocPro MCP 도구를 쓰세요.`,
  summary: 'GameDocPro 로컬 환경. AI 에이전트는 화면 조작 대신 MCP 도구를 쓰세요.',
};
const json = (value: unknown, status = 200) => new Response(JSON.stringify(value), { status, headers: { 'Content-Type': 'application/json' } });
const note = () => document.body.querySelectorAll<HTMLElement>('[data-gamedocpro-agent-guidance]');
const meta = (name: string) => document.head.querySelectorAll<HTMLMetaElement>(`meta[name="${name}"]`);

let container: HTMLDivElement; let root: Root;
beforeEach(() => { vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true); container = document.createElement('div'); document.body.append(container); root = createRoot(container); });
afterEach(async () => {
  await act(async () => root.unmount()); container.remove(); vi.unstubAllGlobals();
  document.head.querySelectorAll('meta[name^="gamedocpro:"], meta[name="ai-agent-guidance"], link[rel="mcp"]').forEach(item => item.remove());
});

describe('AI agent guidance note', () => {
  it('renders one hidden note at the end of the body and the head tags from the endpoint', async () => {
    const fetcher = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => json(local)); vi.stubGlobal('fetch', fetcher);
    const editor = document.createElement('textarea'); document.body.append(editor); editor.focus();
    try {
      await act(async () => root.render(createElement(AgentGuidanceNote)));
      await vi.waitFor(() => expect(note()).toHaveLength(1));
      expect(fetcher.mock.calls[0][0]).toBe(agentGuidancePath);
      const section = note()[0];
      expect(section.getAttribute('role')).toBe('note'); expect(section.getAttribute('aria-label')).toBe('AI 도구 안내');
      expect(section.className).toBe('sr-only'); expect(section.textContent).toBe(local.guidance);
      expect(document.body.lastElementChild).toBe(section); expect(container.contains(section)).toBe(false);
      expect(section.querySelectorAll('a, button, input, [tabindex]')).toHaveLength(0); expect(document.activeElement).toBe(editor);
      expect(meta('gamedocpro:environment')[0].content).toBe('local');
      expect(meta('gamedocpro:mcp')[0].content).toBe(local.mcp_url);
      expect(meta('gamedocpro:mcp-server')[0].content).toBe('gamedocpro-local');
      expect(meta('ai-agent-guidance')[0].content).toBe(local.summary);
      expect(document.head.querySelector<HTMLLinkElement>('link[rel="mcp"]')!.getAttribute('href')).toBe(local.mcp_url);
    } finally { editor.remove(); }
  });

  it('updates existing head tags instead of adding duplicates', () => {
    const stale = document.createElement('meta'); stale.name = 'gamedocpro:environment'; stale.content = 'unknown';
    const extra = document.createElement('meta'); extra.name = 'gamedocpro:environment'; extra.content = 'other';
    document.head.append(stale, extra);
    applyAgentGuidanceHead(local); applyAgentGuidanceHead({ ...local, mcp_url: 'http://127.0.0.1:8765/x' });
    expect(meta('gamedocpro:environment')).toHaveLength(1); expect(meta('gamedocpro:environment')[0]).toBe(stale); expect(stale.content).toBe('local');
    expect(meta('gamedocpro:mcp')).toHaveLength(1); expect(meta('gamedocpro:mcp')[0].content).toBe('http://127.0.0.1:8765/x');
    expect(document.head.querySelectorAll('link[rel="mcp"]')).toHaveLength(1);
  });

  it('names the page origin when the offline development server proxies the local API, never for another host', () => {
    const served = { ...local, origin: api, mcp_url: api + '/api/v1/planning/local/mcp', guidance: `환경(${api}) ${api}/api/v1/planning/local/mcp`, summary: `${api}/api/v1/planning/local/mcp` };
    const page = 'http://127.0.0.1:5173';
    expect(rebaseLocalOrigin(served, page)).toEqual({ ...served, origin: page, mcp_url: page + '/api/v1/planning/local/mcp', guidance: `환경(${page}) ${page}/api/v1/planning/local/mcp`, summary: `${page}/api/v1/planning/local/mcp` });
    expect(rebaseLocalOrigin({ ...served, origin: 'https://other.example.test' }, page).origin).toBe('https://other.example.test');
    expect(rebaseLocalOrigin(served, 'https://other.example.test').origin).toBe(api);
  });

  it.each([
    ['a failed request', async () => { throw new TypeError('offline'); }],
    ['an error status', async () => json({ detail: 'missing' }, 404)],
    ['an invalid body', async () => json({ ...local, environment: 'staging' })],
  ])('falls back to this page origin and an unknown environment on %s', async (_label, fetcher) => {
    vi.stubGlobal('fetch', vi.fn(fetcher));
    await act(async () => root.render(createElement(AgentGuidanceNote)));
    await vi.waitFor(() => expect(note()).toHaveLength(1));
    const fallback = fallbackAgentGuidance(window.location.origin);
    expect(note()[0].textContent).toBe(fallback.guidance); expect(note()[0].dataset.environment).toBe('unknown');
    expect(meta('gamedocpro:environment')[0].content).toBe('unknown');
    expect(meta('gamedocpro:mcp')[0].content).toBe(window.location.origin + '/api/v1/planning/local/mcp');
  });
});
