import { useEffect, useLayoutEffect, useRef, useState, type FormEvent, type KeyboardEvent } from 'react';
import {
  PROVIDER_LABELS, TOOL_LABELS, answerFooter, assistantProviders, cancelRun, forgetConversation,
  inline, listRuns, readRun, segments, startRun, toolDetail,
  type AssistantProvider, type AssistantRun, type AssistantScope, type AssistantSettings, type Provider, type Transport,
} from './assistant';
import { ApiError } from './apiError';
import { changesUrl } from './gitChanges';
import ChoiceMenu from './ChoiceMenu';
import { t } from './i18n';
import { ChromeIcon } from './WorkspaceChrome';
import './assistant.css';

const POLL_MS = 1000;
const STICK_PX = 60;
const maxChars = 20_000;
export const ENTER_MODE_STORAGE_KEY = 'gdp.assistant-enter-desktop.v1';

function mobileDevice() {
  if (typeof navigator === 'undefined') return false;
  const agent = navigator.userAgent || '';
  return /Android|iPhone|iPad|iPod|Mobile/i.test(agent) || (/Macintosh/.test(agent) && navigator.maxTouchPoints > 1);
}

function Markdown({ text }: { text: string }) {
  return <>{segments(text).map((part, index) => part.kind === 'code'
    ? <pre key={index}><code>{part.text}</code></pre>
    : <p key={index} className="assistant-text"><Inline text={part.text} /></p>)}</>;
}
function Inline({ text }: { text: string }) {
  return <>{inline(text).map((part, index) => part.kind === 'code' ? <code key={index}>{part.text}</code>
    : part.kind === 'strong' ? <strong key={index}>{part.text}</strong> : <span key={index}>{part.text}</span>)}</>;
}

function AssistantAnswer({ run }: { run: AssistantRun }) {
  const live = run.status === 'running';
  const lastTool = run.events.reduce((last, event, index) => event.kind === 'tool' ? index : last, -1);
  const text = run.events.slice(lastTool + 1).flatMap(event => event.kind === 'text' ? [event.text] : []).join('\n\n');
  const failed = new Set(run.events.flatMap(event => event.kind === 'tool_result' && !event.ok ? [event.id] : []));
  const calls = run.events.flatMap((event, index) => event.kind === 'tool' ? [{ ...event, index }] : []).slice(-6);
  const messages = run.events.flatMap(event => event.kind === 'error' ? [event.message] : []);
  return <article className={`assistant-message assistant${live ? ' live' : ''}`} aria-label={live ? t('도우미 답변 작성 중') : t('도우미 답변')}>
    {live && calls.map(call => <small key={call.index} className={`assistant-tool${failed.has(call.id) ? ' failed' : ''}`}>
      {[TOOL_LABELS[call.name] ?? call.name, toolDetail(call.input)].filter(Boolean).join(' ').slice(0, 160)}
      {failed.has(call.id) && t(' · 실패')}
    </small>)}
    <Markdown text={text} />
    {messages.map((message, index) => <p className="assistant-error" key={index}>{message}</p>)}
    {run.status === 'failed' && !messages.length && <p className="assistant-error">{t('실행이 끝나지 않았습니다.')}</p>}
    {run.status === 'cancelled' && <p className="assistant-muted">{t('정지했습니다.')}</p>}
    <small className="assistant-hint">{live ? t('작성 중…') : answerFooter(run)}</small>
  </article>;
}

export default function AssistantPanel({ scope: { projectId }, onCollapse, navigate, focusRequest = 0 }: {
  scope: AssistantScope; onCollapse: () => void; navigate: (href: string) => void; focusRequest?: number;
}) {
  const [providers, setProviders] = useState<AssistantProvider[]>();
  const [runs, setRuns] = useState<AssistantRun[]>([]);
  const [current, setCurrent] = useState<string | null>(null);
  const [draft, setDraft] = useState<AssistantSettings>({ provider: 'claude', transport: 'direct', scope: 'read' });
  const [text, setText] = useState('');
  const [busy, setBusy] = useState(false);
  const [loaded, setLoaded] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [pollError, setPollError] = useState<string | null>(null);
  const [confirmEdit, setConfirmEdit] = useState(false);
  const pending = useRef<{ body: string; key: string } | null>(null);
  const sending = useRef(false);
  const heading = useRef<HTMLHeadingElement>(null);
  const log = useRef<HTMLDivElement>(null);
  const input = useRef<HTMLTextAreaElement>(null);
  const stick = useRef(true);
  const [desktopEnter, setDesktopEnter] = useState(() => { try { return localStorage.getItem(ENTER_MODE_STORAGE_KEY) === '1'; } catch { return false; } });
  const mobileEnter = !desktopEnter && mobileDevice();

  const visible = runs.filter(item => item.conversation_id === current);
  const last = visible.at(-1);
  const resumable = visible.filter(run => run.status === 'done' && run.session).at(-1);
  const running = runs.find(run => run.status === 'running');
  const locked = busy || !!running || !loaded;
  const settings = last ?? draft;
  const ready = loaded && !!providers?.some(item => item.id === settings.provider && item.available);

  useEffect(() => { if (focusRequest > 0) heading.current?.focus({ preventScroll: true }); }, [focusRequest]);
  useEffect(() => {
    const controller = new AbortController();
    Promise.all([assistantProviders(controller.signal), listRuns(projectId, controller.signal)]).then(([options, history]) => {
      if (controller.signal.aborted) return;
      setProviders(options.items);
      const provider = options.items.find(item => item.available)?.id;
      if (provider) setDraft(previous => ({ ...previous, provider }));
      setRuns(history.items);
      setCurrent((history.items.find(item => item.status === 'running') ?? history.items.at(-1))?.conversation_id ?? null);
      setLoaded(true);
    }).catch(problem => { if (!controller.signal.aborted) setError(problem.message); });
    return () => controller.abort();
  }, [projectId]);

  // Fetch the selected conversation's output. A run keeps polling even when the dock is collapsed.
  const visibleIds = visible.map(run => run.id).join(',');
  useEffect(() => {
    if (!visibleIds) return;
    const controller = new AbortController();
    let timer: number | undefined;
    let polling: AssistantRun | undefined;
    const update = (run: AssistantRun) => {
      setRuns(previous => previous.map(item => item.id === run.id ? run : item));
    };
    async function poll() {
      try {
        if (!polling) {
          const results = await Promise.all(visibleIds.split(',').map(id => readRun(projectId, id, 0, controller.signal)));
          if (controller.signal.aborted) return;
          results.forEach(update);
          polling = results.find(run => run.status === 'running');
        } else {
          const result = await readRun(projectId, polling.id, polling.next, controller.signal);
          if (controller.signal.aborted) return;
          polling = { ...result, events: [...polling.events, ...result.events] };
          update(polling);
        }
        setPollError(null);
        if (polling?.status === 'running') timer = window.setTimeout(poll, POLL_MS);
      } catch (problem) {
        if (controller.signal.aborted) return;
        setPollError(problem instanceof Error ? problem.message : String(problem));
        if (!(problem instanceof ApiError && problem.status === 404)) timer = window.setTimeout(poll, POLL_MS * 3);
        else void listRuns(projectId, controller.signal).then(result => {
          if (!controller.signal.aborted) {
            setRuns(result.items);
            setCurrent((result.items.find(item => item.status === 'running') ?? result.items.at(-1))?.conversation_id ?? null);
          }
        }).catch(() => {});
      }
    }
    void poll();
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, [projectId, visibleIds]);

  useLayoutEffect(() => {
    const box = log.current;
    if (box && stick.current) box.scrollTop = box.scrollHeight;
  }, [runs, current, error, pollError]);
  useLayoutEffect(() => {
    const box = input.current;
    if (!box) return;
    box.style.height = 'auto';
    box.style.height = `${Math.min(box.scrollHeight, Math.round(window.innerHeight * 0.42))}px`;
  }, [text, providers]);

  async function act(action: () => Promise<void>) {
    if (sending.current) return;
    sending.current = true;
    setBusy(true); setError(null);
    try { await action(); }
    catch (problem) { setError(problem instanceof Error ? problem.message : String(problem)); }
    finally { sending.current = false; setBusy(false); }
  }

  function chooseConversation(id: string | null) {
    setCurrent(id); setConfirmEdit(false); setError(null); setPollError(null);
    pending.current = null;
    stick.current = true;
  }

  function changeSettings(changes: Partial<AssistantSettings> = {}) {
    // A resumed CLI session retains its original tool configuration and permissions.
    setDraft({ provider: settings.provider, transport: settings.transport, scope: current ? 'read' : draft.scope, ...changes });
    chooseConversation(null);
  }

  function send(event?: FormEvent) {
    event?.preventDefault();
    if (!text.trim() || locked || !ready || confirmEdit) return;
    const body = {
      provider: settings.provider, transport: settings.transport, scope: settings.scope, message: text,
      ...(resumable?.session ? { session: resumable.session } : {}),
    };
    const fingerprint = JSON.stringify(body);
    if (pending.current?.body !== fingerprint) pending.current = { body: fingerprint, key: crypto.randomUUID() };
    const request_id = pending.current.key;
    void act(async () => {
      const run = await startRun(projectId, { ...body, request_id });
      setRuns(previous => [...previous.filter(item => item.id !== run.id), run]);
      chooseConversation(run.conversation_id);
      setText(previous => previous === body.message ? '' : previous);
    });
  }

  function stop() {
    if (!running) return;
    void act(async () => { await cancelRun(projectId, running.id); });
  }

  function forget() {
    if (!current || locked) return;
    void act(async () => {
      await forgetConversation(projectId, current);
      setRuns(previous => previous.filter(item => item.conversation_id !== current));
      changeSettings();
    });
  }

  const conversations = new Map<string, string>();
  for (const item of runs) {
    if (!conversations.has(item.conversation_id)) conversations.set(item.conversation_id, item.message.trim().slice(0, 80));
  }
  function keyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (event.key !== 'Enter' || event.nativeEvent.isComposing || event.keyCode === 229) return;
    // Phones (AUTO): Enter breaks the line and Shift+Enter sends. Otherwise Enter sends,
    // Shift+Enter breaks the line natively and Ctrl/Cmd+Enter inserts one.
    if (mobileEnter) {
      if (event.shiftKey) { event.preventDefault(); send(); }
      return;
    }
    if (event.shiftKey) return;
    event.preventDefault();
    if (event.ctrlKey || event.metaKey) { insertNewline(event.currentTarget); return; }
    send();
  }
  function insertNewline(box: HTMLTextAreaElement) {
    const start = box.selectionStart; const end = box.selectionEnd;
    const next = text.slice(0, start) + '\n' + text.slice(end);
    setText(next);
    window.requestAnimationFrame(() => { box.selectionStart = box.selectionEnd = start + 1; });
  }
  function toggleEnterMode() {
    setDesktopEnter(previous => {
      const next = !previous;
      try { localStorage.setItem(ENTER_MODE_STORAGE_KEY, next ? '1' : '0'); } catch { /* browser-only preference */ }
      return next;
    });
  }
  return <div className="assistant-panel">
    <header className="assistant-bar">
      <button type="button" className="assistant-icon assistant-collapse" aria-label={t('AI 도우미 접기')} title={t('접기')} aria-expanded="true" onClick={onCollapse}><span aria-hidden="true">›</span></button>
      <h2 id="assistant-heading" ref={heading} tabIndex={-1}>{t('AI 도우미')}</h2>
      {loaded && <>
        <ChoiceMenu className="assistant-pick" label={t('도우미 대화')} value={current ?? ''} placeholder={t('새 대화')} disabled={locked}
          choices={[...conversations].reverse().map(([value, label]) => ({ value, label }))} onChoose={chooseConversation} />
        <button type="button" className="assistant-icon" aria-label={t('새 대화')} title={t('새 대화')} disabled={locked || !current}
          onClick={() => changeSettings()}><ChromeIcon name="plus" size={16} /></button>
        <button type="button" className="assistant-icon assistant-trash" aria-label={t('대화 목록에서 제거')} title={t('대화 목록에서 제거')} disabled={locked || !current}
          onClick={forget}><ChromeIcon name="trash" size={16} /></button>
      </>}
    </header>
    <div ref={log} className="assistant-log" aria-live="polite" onScroll={event => {
      const box = event.currentTarget; stick.current = box.scrollHeight - box.scrollTop - box.clientHeight < STICK_PX;
    }}>
      {!loaded && !error && <p role="status">{t('도우미를 불러오는 중…')}</p>}
      {loaded && !ready && <p className="assistant-error" role="alert">{t('이 컴퓨터에서 사용할 AI CLI를 설치하고 로그인해 주세요.')}</p>}
      {visible.map(run => <div className="assistant-turn" key={run.id}>
        <article className="assistant-message user" aria-label={t('내 메시지')}><p className="assistant-text">{run.message}</p></article>
        <AssistantAnswer run={run} />
        {run.scope === 'write' && run.status !== 'running' && <p className="assistant-changes">
          <a href={changesUrl(projectId)} onClick={event => {
            if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
            event.preventDefault(); navigate(changesUrl(projectId));
          }}>{t('변경 사항에서 확인')}</a>
        </p>}
      </div>)}
      {(error || pollError) && <p className="assistant-error" role="alert">{error ?? pollError}</p>}
    </div>
    {confirmEdit && <form className="assistant-edit-confirm" onSubmit={event => { event.preventDefault(); changeSettings({ scope: 'write' }); }}>
      <p>{t('편집 모드에서는 도우미가 이 프로젝트의 자료를 고치고 커밋 전 변경으로 저장할 수 있습니다.')}</p>
      <div className="assistant-row">
        <button type="submit" className="assistant-primary" disabled={locked}>{t('편집 모드 켜기')}</button>
        <button type="button" onClick={() => setConfirmEdit(false)}>{t('취소')}</button>
      </div>
    </form>}
    {providers && <form className="assistant-composer-bar" onSubmit={send}>
      <div className="assistant-composer">
        <textarea ref={input} className="assistant-input" aria-label={t('도우미에게 보낼 메시지')} rows={1} value={text} maxLength={maxChars}
          placeholder={mobileEnter ? t('도우미에게 요청… (Shift+Enter 전송, 전송 버튼)') : t('도우미에게 요청… (Enter 전송, Shift/Ctrl+Enter 줄바꿈)')}
          inputMode={desktopEnter && mobileDevice() ? 'none' : undefined}
          onChange={event => setText(event.target.value)} onKeyDown={keyDown} />
        <div className="assistant-composer-tools">
          <div className="assistant-tool-left">
            <ChoiceMenu className="assistant-pill-menu" label={t('AI CLI')} placement="up" chevron={false} prefix={<span aria-hidden="true">◈</span>}
              value={settings.provider} disabled={locked}
              choices={providers.map(item => ({ value: item.id, label: PROVIDER_LABELS[item.id], disabled: !item.available }))}
              onChoose={provider => changeSettings({ provider: provider as Provider })} />
            <ChoiceMenu className="assistant-pill-menu" label={t('도구 호출 방식')} placement="up" chevron={false}
              value={settings.transport} disabled={locked}
              choices={[{ value: 'direct', label: t('직접 호출') }, { value: 'mcp', label: 'MCP' }]}
              onChoose={transport => changeSettings({ transport: transport as Transport })} />
            <ChoiceMenu className={`assistant-pill-menu assistant-permission${settings.scope === 'write' ? ' edit' : ''}`} label={t('권한')} title={t('권한 (읽기·편집)')} placement="up" chevron={false}
              prefix={<span className="assistant-permission-dot" aria-hidden="true" />}
              value={settings.scope} disabled={locked}
              choices={[{ value: 'read', label: t('읽기') }, { value: 'write', label: t('편집') }]}
              onChoose={scope => scope === 'write' ? setConfirmEdit(true) : changeSettings({ scope: 'read' })} />
          </div>
        </div>
        <div className="assistant-divider-row">
          <span className="assistant-divider-line" aria-hidden="true" />
          <div className="assistant-tool-right">
            {running
              ? <button type="button" className="assistant-send" aria-label={t('정지')} title={t('정지')} disabled={busy} onClick={stop}>
                <svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><rect x="6" y="6" width="12" height="12" rx="1.5" /></svg>
              </button>
              : <button type="submit" className="assistant-send" aria-label={t('보내기')} title={t('보내기')} disabled={busy || !ready || !text.trim()}>
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.6" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d="M12 19V5" /><path d="m6 11 6-6 6 6" /></svg>
              </button>}
            <button type="button" className="assistant-enter-mode" aria-pressed={desktopEnter}
              aria-label={desktopEnter ? t('Enter 입력 방식: PC') : t('Enter 입력 방식: AUTO')}
              title={desktopEnter ? t('Enter 입력 방식: PC (Enter 전송)') : t('Enter 입력 방식: AUTO (기기 기준)')} onClick={toggleEnterMode}>
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><rect x="2" y="3" width="20" height="18" rx="3" /><path d="M18 8v5a3 3 0 0 1-3 3H8m0 0 3-3m-3 3 3 3" /></svg>
            </button>
          </div>
        </div>
        <div className="assistant-extra-row">
          <span className="assistant-working">{text.length > maxChars * 0.9 ? t('{length}/{max}자', { length: text.length.toLocaleString(), max: maxChars.toLocaleString() }) : ''}</span>
        </div>
      </div>
    </form>}
  </div>;
}
