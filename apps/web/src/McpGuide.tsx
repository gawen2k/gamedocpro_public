import { useLayoutEffect, useRef, useState, type MouseEvent, type ReactNode } from 'react';
import BrandTitle from './BrandTitle';
import { focusPageHeading } from './focusPageHeading';
import { ChromeIcon } from './WorkspaceChrome';
import { t } from './i18n';
import './settings.css';
import './mcp-guide.css';

type Navigate = (path: string) => void;

const markupPattern = /<(strong|code)>([\s\S]*?)<\/\1>/;
/** Renders a translated sentence whose `<strong>` and `<code>` parts become elements, so English can reorder them. */
function markup(text: string): ReactNode[] {
  const parts: ReactNode[] = [];
  let rest = text;
  for (let index = 0; rest; index += 1) {
    const match = markupPattern.exec(rest);
    if (!match) { parts.push(rest); break; }
    if (match.index > 0) parts.push(rest.slice(0, match.index));
    parts.push(match[1] === 'code' ? <code key={index}>{match[2]}</code> : <strong key={index}>{match[2]}</strong>);
    rest = rest.slice(match.index + match[0].length);
  }
  return parts;
}

function Link({ to, navigate, children }: { to: string; navigate: Navigate; children: ReactNode }) {
  function follow(event: MouseEvent<HTMLAnchorElement>) {
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault(); navigate(to);
  }
  return <a href={to} onClick={follow}>{children}</a>;
}

function McpGuideBody({ navigate, embedded = false, onClose }: { navigate: Navigate; embedded?: boolean; onClose?: () => void }) {
  const [copyMessage, setCopyMessage] = useState('');
  const mcpUrl = `${window.location.origin}/api/v1/planning/local/mcp`;
  async function copyAddress() {
    try { await navigator.clipboard.writeText(mcpUrl); setCopyMessage(t('MCP 주소를 복사했습니다.')); }
    catch { setCopyMessage(t('복사하지 못했습니다. 주소를 선택해 직접 복사해 주세요.')); }
  }
  const inputId = embedded ? 'settings-mcp-guide-url' : 'mcp-guide-url';
  return <>
    <div className={embedded ? 'mcp-guide-embedded-stack' : 'mcp-guide-grid'}>
      <section className="settings-panel mcp-guide-primary">
        {embedded ? (
          <div className="mcp-guide-inline-head">
            <div><p className="settings-kicker">EXTERNAL AI · MCP</p><h3>{t('MCP 연결 안내')}</h3></div>
            {onClose && <button type="button" onClick={onClose}>{t('안내 닫기')}</button>}
          </div>
        ) : (
          <><p className="settings-kicker">SETUP</p><h2>{t('외부 AI 연결하기')}</h2></>
        )}
        <ol>
          <li><strong>{t('GameDocPro 실행')}</strong><p>{t('AI를 쓰는 동안 이 컴퓨터에서 GameDocPro를 켜 두세요. 아래 주소는 프로그램이 실행 중일 때만 응답합니다.')}</p></li>
          <li><strong>{t('프로젝트 토큰 발급')}</strong><p>{markup(t('연결할 프로젝트의 설정에서 <strong>로컬 MCP 연결</strong>을 여세요. 연결 이름과 허용 범위를 정하고 토큰을 발급합니다. 문서를 고치게 하려면 <strong>읽기와 문서 편집</strong>을 선택하세요.'))}</p>
            <p>{t('토큰은 발급할 때 한 번만 표시되며 그 프로젝트에만 유효합니다.')}</p></li>
          <li><strong>{t('AI에 주소와 토큰 추가')}</strong><p>{markup(t('이 컴퓨터에서 실행하는 AI 앱의 MCP 설정에 Streamable HTTP 서버로 아래 주소를 넣고, 발급한 토큰을 <code>Authorization: Bearer</code> 헤더로 등록하세요.'))}</p>
            <div className="mcp-guide-address"><label htmlFor={inputId}>{t('MCP 주소')}</label><div className="mcp-guide-address-row"><input id={inputId} readOnly value={mcpUrl} onFocus={event => event.target.select()} /><button type="button" className="settings-copy-btn" onClick={() => { void copyAddress(); }}><ChromeIcon name="copy" size={15} /><span>{t('복사')}</span></button></div></div>
            {copyMessage && <p role="status">{copyMessage}</p>}</li>
          <li><strong>{t('연결 확인')}</strong><p>{t('AI에게 연결된 프로젝트의 문서 목록을 보여 달라고 요청해 보세요. 프로젝트 이름이 보이면 연결된 것입니다.')}</p></li>
        </ol>
        {!embedded && <Link to="/settings" navigate={navigate}>{t('설정에서 프로젝트별 토큰 확인 →')}</Link>}
      </section>
      {!embedded && (
        <aside className="settings-panel mcp-guide-boundary"><p className="settings-kicker">REVIEW & CONTROL</p><h2>{t('변경 확인과 연결 해제')}</h2><p>{t('AI가 고친 문서는 바로 저장되지만 커밋되지 않습니다. 게임닥 변경 사항 화면에서 diff를 확인하고 골라서 커밋합니다.')}</p><p>{t('토큰은 발급한 화면에서 언제든 철회할 수 있습니다.')}</p><p>{t('연결한 AI가 읽은 자료를 해당 AI 공급자에게 전송할 수 있습니다.')}</p></aside>
      )}
    </div>
    <section className="settings-panel"><p className="settings-kicker">TROUBLESHOOTING</p>{embedded ? <h4>{t('연결이 안 되나요?')}</h4> : <h2>{t('연결이 안 되나요?')}</h2>}
      <ul>
        <li>{markup(t('<strong>연결할 수 없다고 나오면</strong> GameDocPro가 실행 중인지, AI에 넣은 주소의 포트가 이 화면의 주소와 같은지 확인하세요.'))}</li>
        <li>{markup(t('<strong>401이 나오면</strong> 토큰이 빠졌거나 철회된 것입니다. 새 토큰을 발급해 AI 설정의 값을 바꾸세요.'))}</li>
        <li>{markup(t('<strong>다른 프로젝트가 보이거나 문서 편집이 거부되면</strong> 토큰을 발급한 프로젝트와 허용 범위를 확인하세요.'))}</li>
      </ul>
    </section>
  </>;
}

export function McpGuideInline({ navigate, onClose }: { navigate: Navigate; onClose: () => void }) {
  return <div className="mcp-guide mcp-guide-inline" aria-label={t('MCP 연결 안내')}>
    <McpGuideBody navigate={navigate} embedded onClose={onClose} />
  </div>;
}

export default function McpGuide({ navigate }: { navigate: Navigate }) {
  const heading = useRef<HTMLHeadingElement>(null);
  useLayoutEffect(() => heading.current ? focusPageHeading(heading.current) : undefined, []);
  return <div className="settings-shell mcp-guide">
    <header className="settings-header"><Link to="/main" navigate={navigate}><BrandTitle /></Link><Link to="/settings" navigate={navigate}>{t('설정으로 돌아가기 →')}</Link></header>
    <main className="settings-main">
      <div className="settings-page-heading"><p className="settings-kicker">EXTERNAL AI · MCP</p><h1 ref={heading} tabIndex={-1}>{t('외부 AI 연결 안내')}</h1><p>{t('사용하는 AI에서 게임닥 프로젝트를 읽고, 문서를 직접 만들거나 고칠 수 있습니다.')}</p></div>
      <McpGuideBody navigate={navigate} />
    </main>
  </div>;
}
