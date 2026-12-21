import { useEffect, useState, type FormEvent } from 'react';
import { apiMessage } from './apiError';
import { projectRequest } from './project';
import { t } from './i18n';

type Token = {
  id: string;
  name: string;
  scope: 'read' | 'write';
  allow_commit?: boolean;
  last_used_at: string | null;
  created_at: string;
};

export default function LocalPlanningTokens({ projectId }: { projectId: string }) {
  const path = `/projects/${encodeURIComponent(projectId)}/planning/local/tokens`;
  const [items, setItems] = useState<Token[]>([]);
  const [name, setName] = useState('');
  const [scope, setScope] = useState<Token['scope']>('read');
  const [allowCommit, setAllowCommit] = useState(false);
  const [secret, setSecret] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    void projectRequest<{ items: Token[] }>(path, { signal: controller.signal })
      .then(result => { if (!controller.signal.aborted) setItems(result.items); })
      .catch(problem => { if (!controller.signal.aborted) setError(apiMessage(problem)); });
    return () => controller.abort();
  }, [path, revision]);

  async function create(event: FormEvent) {
    event.preventDefault();
    if (!name.trim() || busy) return;
    setBusy(true);
    setError('');
    try {
      const result = await projectRequest<Token & { token: string }>(path, {
        body: { name: name.trim(), scope, allow_commit: scope === 'write' && allowCommit },
        key: crypto.randomUUID(),
      });
      setSecret(result.token);
      setName('');
      setAllowCommit(false);
      setRevision(value => value + 1);
    } catch (problem) { setError(apiMessage(problem)); }
    finally { setBusy(false); }
  }

  async function toggleCommit(item: Token) {
    setBusy(true);
    setError('');
    try {
      const updated = await projectRequest<Token>(`${path}/${item.id}`, {
        method: 'PATCH',
        body: { allow_commit: !item.allow_commit },
        key: crypto.randomUUID(),
      });
      setItems(current => current.map(entry => (entry.id === item.id ? { ...entry, allow_commit: updated.allow_commit } : entry)));
    } catch (problem) { setError(apiMessage(problem)); }
    finally { setBusy(false); }
  }

  async function revoke(item: Token) {
    setBusy(true);
    setError('');
    try {
      await projectRequest(`${path}/${item.id}/revoke`, { body: {}, key: crypto.randomUUID() });
      setSecret('');
      setRevision(value => value + 1);
    } catch (problem) { setError(apiMessage(problem)); }
    finally { setBusy(false); }
  }

  return <details className="local-mcp-tokens" aria-label={t('로컬 MCP 토큰')}>
    <summary>{t('로컬 MCP 연결')}</summary>
    <label>{t('MCP 주소')} <input readOnly value={`${window.location.origin}/api/v1/planning/local/mcp`}
      onFocus={event => event.target.select()} /></label>
    <form onSubmit={event => { void create(event); }}>
      <label>{t('연결 이름')} <input maxLength={128} required value={name} onChange={event => setName(event.target.value)} /></label>
      <label>{t('허용 범위')} <select value={scope} onChange={event => {
        const next = event.target.value === 'write' ? 'write' : 'read';
        setScope(next);
        if (next !== 'write') setAllowCommit(false);
      }}>
        <option value="read">{t('읽기')}</option><option value="write">{t('읽기와 문서 편집')}</option>
      </select></label>
      {scope === 'write' && (
        <div className="local-mcp-commit-row">
          <button
            type="button"
            role="switch"
            className="local-mcp-switch"
            aria-checked={allowCommit}
            aria-label={t('새 토큰 Git 커밋 허용')}
            disabled={busy}
            onClick={() => setAllowCommit(value => !value)}
          >
            <span aria-hidden="true" />
          </button>
          <span>{allowCommit ? t('Git 커밋 허용 켜짐') : t('Git 커밋 허용 꺼짐 (기본)')}</span>
        </div>
      )}
      <button type="submit" disabled={busy || !name.trim()}>{t('토큰 발급')}</button>
    </form>
    {error && <p role="alert">{error}</p>}
    {secret && <div>
      <label>{t('발급한 토큰')} <input readOnly value={secret} onFocus={event => event.target.select()} /></label>
      <p>{t('토큰은 이번에만 표시됩니다. 연결할 앱의 Bearer 토큰으로 저장하세요.')}</p>
      <button type="button" onClick={() => setSecret('')}>{t('토큰 숨기기')}</button>
    </div>}
    {items.length > 0 ? <ul>{items.map(item => <li key={item.id}>
      <strong>{item.name}</strong> · {item.scope === 'write' ? t('읽기와 문서 편집') : t('읽기')}{item.allow_commit ? ` · ${t('Git 커밋 허용')}` : ''}
      <div>{t('발급 {created} · 마지막 사용 {used}', { created: new Date(item.created_at).toLocaleString(), used: item.last_used_at ? new Date(item.last_used_at).toLocaleString() : t('사용 전') })}</div>
      {item.scope === 'write' && (
        <div className="local-mcp-commit-row">
          <button
            type="button"
            role="switch"
            className="local-mcp-switch"
            aria-checked={Boolean(item.allow_commit)}
            aria-label={t('{name} Git 커밋 허용', { name: item.name })}
            disabled={busy}
            onClick={() => { void toggleCommit(item); }}
          >
            <span aria-hidden="true" />
          </button>
          <span>{item.allow_commit ? t('Git 커밋 허용 켜짐') : t('Git 커밋 허용 꺼짐')}</span>
        </div>
      )}
      <button type="button" disabled={busy} onClick={() => { void revoke(item); }} aria-label={t('{name} 토큰 철회', { name: item.name })}>{t('철회')}</button>
    </li>)}</ul> : <p>{t('발급한 토큰이 없습니다.')}</p>}
  </details>;
}
