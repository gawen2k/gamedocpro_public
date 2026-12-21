import LanguageSwitch from './LanguageSwitch';
import './language-switch.css';
import { lazy, Suspense, useCallback, useEffect, useLayoutEffect, useRef, useState, type KeyboardEvent, type MouseEvent, type ReactNode } from 'react';
import './settings.css';
import BrandTitle from './BrandTitle';
import Modal from './Modal';
import { focusPageHeading } from './focusPageHeading';
import LocalMcpOverview from './LocalMcpOverview';
import { McpGuideInline } from './McpGuide';
import { projectSearchScope } from './search';
import { t } from './i18n';

const SettingsProjectPanel = lazy(() => import('./SettingsProjectPanel'));

type Navigate = (path: string) => void;
function Link({ to, navigate, children, className }: { to: string; navigate: Navigate; children: ReactNode; className?: string }) {
  function follow(event: MouseEvent<HTMLAnchorElement>) {
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault(); navigate(to);
  }
  return <a href={to} onClick={follow} className={className}>{children}</a>;
}

type SettingsTabId = 'ai' | 'project' | 'runtime';
type TabItem = { id: SettingsTabId; label: string };

/** Real tabs: switches the active panel in place (sidebar list on desktop, sticky pills on mobile). */
function SettingsTabs({ items, active, onSelect }: { items: TabItem[]; active: SettingsTabId; onSelect: (id: SettingsTabId) => void }) {
  const tabRefs = useRef<Partial<Record<SettingsTabId, HTMLButtonElement | null>>>({});

  function move(index: number) {
    const next = items[index];
    if (!next) return;
    onSelect(next.id);
    const node = tabRefs.current[next.id];
    node?.focus();
    node?.scrollIntoView?.({ block: 'nearest', inline: 'nearest' });
  }

  function handleKeyDown(event: KeyboardEvent<HTMLButtonElement>, index: number) {
    if (event.key === 'ArrowDown' || event.key === 'ArrowRight') {
      event.preventDefault();
      move((index + 1) % items.length);
    } else if (event.key === 'ArrowUp' || event.key === 'ArrowLeft') {
      event.preventDefault();
      move((index - 1 + items.length) % items.length);
    } else if (event.key === 'Home') {
      event.preventDefault();
      move(0);
    } else if (event.key === 'End') {
      event.preventDefault();
      move(items.length - 1);
    }
  }

  return (
    <div className="settings-nav" role="tablist" aria-label={t('설정 구역')}>
      {items.map((item, index) => {
        const selected = active === item.id;
        return (
          <button
            key={item.id}
            ref={node => { tabRefs.current[item.id] = node; }}
            type="button"
            role="tab"
            id={`settings-tab-${item.id}`}
            className="settings-nav-tab"
            aria-selected={selected}
            aria-controls={`settings-panel-${item.id}`}
            tabIndex={selected ? 0 : -1}
            onClick={() => onSelect(item.id)}
            onKeyDown={event => handleKeyDown(event, index)}
          >
            {item.label}
          </button>
        );
      })}
    </div>
  );
}

/** The settings screen; with `onClose` it renders as a popup over the current page instead of a page. */
export default function SettingsApp({ navigate, onClose, projectScope }: { navigate: Navigate; onClose?: () => void; projectScope?: { projectId: string } | null }) {
  const [activeTab, setActiveTab] = useState<SettingsTabId>('ai');
  const [visitedProject, setVisitedProject] = useState(false);
  const [mcpGuideOpen, setMcpGuideOpen] = useState(false);
  const contentRef = useRef<HTMLDivElement>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  useLayoutEffect(() => {
    const node = heading.current;
    if (!node || onClose) return;
    return focusPageHeading(node);
  }, []);
  const resolvedScope = projectScope !== undefined ? projectScope : projectSearchScope(window.location.pathname, window.location.search);
  const tabs: TabItem[] = [
    { id: 'ai', label: t('외부 AI 연결') },
    ...(resolvedScope ? [{ id: 'project' as const, label: t('프로젝트') }] : []),
    { id: 'runtime', label: t('실행 환경') },
  ];
  const effectiveTab: SettingsTabId = tabs.some(tab => tab.id === activeTab) ? activeTab : 'ai';
  useEffect(() => {
    if (effectiveTab === 'project' && !visitedProject) setVisitedProject(true);
  }, [effectiveTab, visitedProject]);
  const handleTabSelect = useCallback((id: SettingsTabId) => {
    setActiveTab(id);
    const modalBody = contentRef.current?.closest<HTMLElement>('.modal-body');
    if (modalBody) modalBody.scrollTop = 0;
  }, []);
  const description = t('외부 AI 연결과 프로젝트, 실행 환경을 관리합니다.');
  const body = <div className="settings-layout">
    <SettingsTabs items={tabs} active={effectiveTab} onSelect={handleTabSelect} />
    <div ref={contentRef} className="settings-content">
      <div className="settings-panels">
        <section
          id="settings-panel-ai"
          role="tabpanel"
          aria-labelledby="settings-tab-ai"
          aria-hidden={effectiveTab !== 'ai' || undefined}
          className="settings-group settings-ai-group"
          hidden={effectiveTab !== 'ai'}
        >
          <div className="settings-group-heading">
            <h2 id="settings-ai-heading" tabIndex={-1}>{t('외부 AI 연결')}</h2>
            <span className="settings-chip">MCP</span>
            <button
              type="button"
              className="settings-group-link settings-group-link-btn"
              aria-expanded={mcpGuideOpen}
              aria-controls="settings-mcp-guide-panel"
              onClick={() => setMcpGuideOpen(value => !value)}
            >
              {mcpGuideOpen ? t('MCP 연결 안내 닫기') : <>{t('MCP 연결 안내')} <span aria-hidden="true">→</span></>}
            </button>
          </div>
          <div id="settings-ai-body">
            {mcpGuideOpen && (
              <div id="settings-mcp-guide-panel">
                <McpGuideInline navigate={navigate} onClose={() => setMcpGuideOpen(false)} />
              </div>
            )}
            <LocalMcpOverview navigate={navigate} />
          </div>
        </section>
        {resolvedScope && (
          <section
            id="settings-panel-project"
            role="tabpanel"
            aria-labelledby="settings-tab-project"
            aria-hidden={effectiveTab !== 'project' || undefined}
            className="settings-group"
            hidden={effectiveTab !== 'project'}
          >
            <div className="settings-group-heading"><h2 id="settings-project-heading" tabIndex={-1}>{t('프로젝트')}</h2></div>
            {visitedProject && (
              <Suspense fallback={<p role="status">{t('프로젝트 설정을 불러오는 중…')}</p>}>
                <SettingsProjectPanel key={resolvedScope.projectId} scope={resolvedScope} navigate={navigate} onClose={onClose} />
              </Suspense>
            )}
          </section>
        )}
        <section
          id="settings-panel-runtime"
          role="tabpanel"
          aria-labelledby="settings-tab-runtime"
          aria-hidden={effectiveTab !== 'runtime' || undefined}
          className="settings-group"
          hidden={effectiveTab !== 'runtime'}
        >
          <div className="settings-group-heading"><h2 id="settings-runtime-heading" tabIndex={-1}>{t('실행 환경')}</h2></div>
          <div className="settings-panel"><dl className="settings-facts"><div><dt>{t('실행 방식')}</dt><dd>{t('이 컴퓨터에서 실행 중')}</dd></div><div><dt>{t('자료 보관')}</dt><dd>{t('문서·시트·미디어와 Git 기록을 이 컴퓨터의 프로젝트 폴더에 저장합니다')}</dd></div><div><dt>{t('앱 시작·종료')}</dt><dd>{t('실행한 터미널에서 관리합니다')}</dd></div></dl></div>
        </section>
      </div>
    </div>
  </div>;
  if (onClose) return <Modal title={t('설정')} brand={<BrandTitle />} description={description} labelledBy="settings-dialog-heading" className="modal-settings" onClose={onClose}>
    <div className="settings-shell settings-dialog"><div className="settings-main">{body}</div></div>
  </Modal>;
  return <div className="settings-shell">
    <header className="settings-header"><Link to="/main" navigate={navigate} className="settings-brand"><BrandTitle /></Link><Link to="/main" navigate={navigate} className="settings-back"><span aria-hidden="true">←</span>{t('현재 프로젝트로')}</Link><LanguageSwitch /></header>
    <main className="settings-main"><div className="settings-page-heading"><h1 ref={heading} tabIndex={-1}>{t('설정')}</h1><p>{description}</p></div>
      {body}
    </main>
  </div>;
}
