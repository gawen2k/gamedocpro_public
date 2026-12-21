import { useEffect, useState } from 'react';
import { createPortal } from 'react-dom';
import type { AgentGuidance } from '../../../packages/contracts/http-types';
import { t } from './i18n';

// Steers a browser-driving AI agent to the connected MCP tools and names this page's environment
// (docs/dev/planning-mcp.md#ai-에이전트-안내). Guidance only: it blocks nothing and holds no focusable content.
export const agentGuidancePath = '/api/v1/agent-guidance';
const mcpPath = '/api/v1/planning/local/mcp';

export type AgentGuidanceView = Omit<AgentGuidance, 'environment'> & { environment: AgentGuidance['environment'] | 'unknown' };

export function fallbackAgentGuidance(origin: string): AgentGuidanceView {
  const mcpUrl = origin + mcpPath;
  return {
    environment: 'unknown', environment_label: t('확인 안 됨'), origin, mcp_url: mcpUrl, mcp_server: 'unknown', mcp_title: 'GameDocPro',
    guidance: t('이 화면({origin})의 GameDocPro 환경을 확인하지 못했습니다. AI 에이전트는 문서·시트를 바꿀 때 이 화면을 조작하지 말고 연결된 GameDocPro MCP 도구({mcpUrl})를 쓰세요. 저장한 내용은 커밋 전 상태이며 커밋은 사용자가 변경 사항 화면에서 하거나, Git 커밋이 허용된 연결에서 사용자가 요청하면 MCP commit_working_changes로 합니다. 연결된 MCP의 환경이 이 화면과 다르면 사용자에게 확인하고, 사용자가 화면 조작을 직접 요청하면 따르세요.', { origin, mcpUrl }),
    summary: t('GameDocPro 환경 확인 안 됨. AI 에이전트는 문서·시트를 바꿀 때 화면 조작 대신 MCP 도구({mcpUrl})를 쓰고, 사용자가 화면 조작을 요청하면 따르세요.', { mcpUrl }),
  };
}

const text = (value: unknown, limit: number) => typeof value === 'string' && value.length > 0 && value.length <= limit;

export function validAgentGuidance(value: unknown): value is AgentGuidance {
  if (!value || typeof value !== 'object') return false;
  const item = value as Record<string, unknown>;
  return item.environment === 'local' && text(item.environment_label, 32) && text(item.origin, 512)
    && text(item.mcp_url, 600) && text(item.mcp_server, 64) && text(item.mcp_title, 64) && text(item.guidance, 2000) && text(item.summary, 600);
}

function upsert(head: HTMLHeadElement, selector: string, create: () => HTMLElement, attribute: 'content' | 'href', value: string) {
  const found = head.querySelectorAll<HTMLElement>(selector);
  found.forEach((element, index) => { if (index > 0) element.remove(); });
  const element = found[0] ?? head.appendChild(create());
  element.setAttribute(attribute, value);
}

/** Sets the environment/MCP head tags, updating existing ones instead of adding duplicates. */
export function applyAgentGuidanceHead(view: AgentGuidanceView, doc: Document = document) {
  const meta = (name: string, value: string) => upsert(doc.head, `meta[name="${name}"]`, () => {
    const element = doc.createElement('meta'); element.setAttribute('name', name); return element;
  }, 'content', value);
  meta('gamedocpro:environment', view.environment);
  meta('gamedocpro:mcp', view.mcp_url);
  meta('gamedocpro:mcp-server', view.mcp_server);
  meta('ai-agent-guidance', view.summary);
  upsert(doc.head, 'link[rel="mcp"]', () => { const element = doc.createElement('link'); element.setAttribute('rel', 'mcp'); return element; }, 'href', view.mcp_url);
}

const loopback = (origin: string) => { try { const url = new URL(origin); return url.protocol === 'http:' && ['127.0.0.1', 'localhost'].includes(url.hostname); } catch { return false; } };

/** The development web server proxies the API on another loopback port; name the page's own origin. */
export function rebaseLocalOrigin(view: AgentGuidance, pageOrigin: string): AgentGuidance {
  if (view.origin === pageOrigin || !loopback(view.origin) || !loopback(pageOrigin)) return view;
  const swap = (value: string) => value.split(view.origin).join(pageOrigin);
  return { ...view, origin: pageOrigin, mcp_url: swap(view.mcp_url), guidance: swap(view.guidance), summary: swap(view.summary) };
}

export async function loadAgentGuidance(fetcher: typeof fetch = fetch, origin = window.location.origin): Promise<AgentGuidanceView> {
  try {
    const response = await fetcher(agentGuidancePath, { headers: { Accept: 'application/json' }, credentials: 'same-origin', cache: 'no-store' });
    if (response.ok) {
      const value: unknown = await response.json();
      if (validAgentGuidance(value)) return rebaseLocalOrigin(value, origin);
    }
  } catch { /* fall back below */ }
  return fallbackAgentGuidance(origin);
}

export default function AgentGuidanceNote() {
  const [view, setView] = useState<AgentGuidanceView | null>(null);
  useEffect(() => {
    let active = true;
    void loadAgentGuidance().then(value => { if (active) setView(value); });
    return () => { active = false; };
  }, []);
  useEffect(() => { if (view) applyAgentGuidanceHead(view); }, [view]);
  if (!view) return null;
  // Rendered at the end of <body>, visually hidden but present in the accessibility tree.
  return createPortal(<section role="note" aria-label={t('AI 도구 안내')} className="sr-only" data-gamedocpro-agent-guidance=""
    data-environment={view.environment}><p>{view.guidance}</p></section>, document.body);
}
