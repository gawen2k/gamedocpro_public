import { createHash, webcrypto } from 'node:crypto';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { beforeUIRefreshEvent, loadedUIAssets, monitorUIVersion, uiFingerprint, uiRefreshParameter, validateUIVersion, type UIRefreshState } from './uiVersion';

const oldAssets = ['/assets/ui-old.css', '/assets/ui-old.js'];
const newAssets = ['/assets/ui-new.css', '/assets/ui-new.js'];
function version(assets = newAssets) { return { schema_version: 1, assets, fingerprint: createHash('sha256').update(JSON.stringify(assets)).digest('hex') }; }
function response(value: unknown, status = 200) { return new Response(JSON.stringify(value), { status, headers: { 'Content-Type': 'application/json' } }); }
const watchers: ReturnType<typeof monitorUIVersion>[] = [];
const removals: (() => void)[] = [];
function listen(name: string, callback: EventListener) { window.addEventListener(name, callback); removals.push(() => window.removeEventListener(name, callback)); }
function watch(fetcher: typeof fetch = vi.fn(async () => response(version()))) {
  const states: UIRefreshState[] = []; const navigate = vi.fn();
  const watcher = monitorUIVersion({ assets: oldAssets, onState: state => states.push(state), fetcher, navigate });
  watchers.push(watcher); return { watcher, states, navigate, fetcher };
}
async function waiting(states: UIRefreshState[]) { await vi.waitFor(() => expect(states).toContain('waiting')); }
beforeEach(() => {
  vi.useFakeTimers(); vi.stubGlobal('crypto', webcrypto); sessionStorage.clear();
  window.history.replaceState(null, '', '/settings?next=settings#runtime');
  vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible');
});
afterEach(() => {
  for (const watcher of watchers.splice(0)) watcher.stop();
  for (const remove of removals.splice(0)) remove();
  document.head.innerHTML = ''; document.body.innerHTML = ''; sessionStorage.clear();
  vi.restoreAllMocks(); vi.unstubAllGlobals(); vi.useRealTimers();
});

describe('web UI asset identity', () => {
  it('uses the actual initial entry assets and ignores external scripts and preloads', async () => {
    document.head.innerHTML = '<script type="module" src="/assets/ui-old.js"></script><link rel="stylesheet" href="/assets/ui-old.css"><script defer src="https://analytics.example.test/beacon.js"></script><link rel="modulepreload" href="/assets/later.js">';
    const initial = loadedUIAssets(document);
    expect(initial).toEqual(oldAssets);
    document.head.insertAdjacentHTML('beforeend', '<link rel="stylesheet" href="/assets/later.css">');
    expect(initial).toEqual(oldAssets);
    expect(await uiFingerprint(initial!)).toBe(version(oldAssets).fingerprint);
    expect(loadedUIAssets(new DOMParser().parseFromString('<script type="module" src="/src/main.tsx"></script>', 'text/html'))).toBeNull();
  });
  it('rejects a checksum mismatch, malformed paths, duplicate or unsorted assets', async () => {
    expect(await validateUIVersion(version())).toEqual(version());
    for (const item of [
      { ...version(), fingerprint: '0'.repeat(64) }, version(['/assets/../secret.js']),
      version(['/assets/ui-new.js', '/assets/ui-new.css']), version(['/assets/ui-new.js', '/assets/ui-new.js']),
      version(['/assets/.secret.js']), version(['/assets/a.js?q=1']), { ...version(), release: 'unexpected' },
    ]) expect(await validateUIVersion(item)).toBeNull();
  });
});

describe('safe UI updates', () => {
  it('detects an already stale tab from its loaded assets, then navigates once with its URL state', async () => {
    const value = watch(); await waiting(value.states);
    await vi.advanceTimersByTimeAsync(2500);
    expect(value.navigate).toHaveBeenCalledTimes(1);
    const url = new URL(value.navigate.mock.calls[0][0]);
    expect(url.pathname).toBe('/settings'); expect(url.searchParams.get('next')).toBe('settings'); expect(url.hash).toBe('#runtime');
    expect(url.searchParams.get(uiRefreshParameter)).toBe(version().fingerprint);
    expect(value.fetcher).toHaveBeenCalledWith(expect.stringMatching(/^\/api\/v1\/ui-version\?check=\d+$/), expect.objectContaining({ method: 'GET', cache: 'no-store', credentials: 'same-origin', redirect: 'error' }));
    await vi.advanceTimersByTimeAsync(65000); expect(value.navigate).toHaveBeenCalledTimes(1);
  });
  it('keeps both form and existing workspace guards and resumes after they are released', async () => {
    let formDirty = true; let workspaceBusy = true; const workspaceCheck = vi.fn();
    listen(beforeUIRefreshEvent, event => { if (formDirty) event.preventDefault(); });
    listen('gdp:before-navigate', event => { workspaceCheck(); if (workspaceBusy) event.preventDefault(); });
    const value = watch(); await waiting(value.states); await vi.advanceTimersByTimeAsync(2500);
    expect(value.navigate).not.toHaveBeenCalled(); expect(workspaceCheck).not.toHaveBeenCalled();
    formDirty = false; await vi.advanceTimersByTimeAsync(1000); expect(workspaceCheck).toHaveBeenCalled(); expect(value.navigate).not.toHaveBeenCalled();
    workspaceBusy = false; await vi.advanceTimersByTimeAsync(1000); expect(value.navigate).toHaveBeenCalledTimes(1);
  });
  it('preserves Korean composition and waits after the last user interaction', async () => {
    const value = watch(); await waiting(value.states);
    window.dispatchEvent(new CompositionEvent('compositionstart'));
    await vi.advanceTimersByTimeAsync(5000); expect(value.navigate).not.toHaveBeenCalled();
    window.dispatchEvent(new CompositionEvent('compositionend'));
    await vi.advanceTimersByTimeAsync(1000); expect(value.navigate).not.toHaveBeenCalled();
    window.dispatchEvent(new Event('input'));
    await vi.advanceTimersByTimeAsync(1000); expect(value.navigate).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(2500); expect(value.navigate).toHaveBeenCalledTimes(1);
  });
  it('honors memory-only transfer beforeunload guards without initiating a native navigation', async () => {
    let uncertain = true;
    listen('beforeunload', event => { if (uncertain) { event.preventDefault(); event.returnValue = false; } });
    const value = watch(); await waiting(value.states); await vi.advanceTimersByTimeAsync(3000);
    expect(value.navigate).not.toHaveBeenCalled();
    uncertain = false; await vi.advanceTimersByTimeAsync(1000); expect(value.navigate).toHaveBeenCalledTimes(1);
  });
  it('defers while a modal or hidden tab is active and checks again on return', async () => {
    const modal = document.createElement('dialog'); modal.setAttribute('open', ''); document.body.append(modal);
    const value = watch(); await waiting(value.states); await vi.advanceTimersByTimeAsync(2500); expect(value.navigate).not.toHaveBeenCalled();
    vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden'); modal.remove();
    await vi.advanceTimersByTimeAsync(65000); expect(value.navigate).not.toHaveBeenCalled(); expect(value.fetcher).toHaveBeenCalledTimes(1);
    vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible'); window.dispatchEvent(new Event('focus'));
    await vi.waitFor(() => expect(value.navigate).toHaveBeenCalledTimes(1));
  });
  it.each(['http', 'network', 'checksum', 'html'] as const)('keeps the screen on a %s version-check failure', async failure => {
    const fetcher = vi.fn(async () => {
      if (failure === 'network') throw new TypeError('offline');
      if (failure === 'html') return new Response('<html>proxy</html>', { headers: { 'Content-Type': 'text/html' } });
      return response(failure === 'checksum' ? { ...version(), fingerprint: '0'.repeat(64) } : {}, failure === 'http' ? 503 : 200);
    });
    const value = watch(fetcher); await vi.waitFor(() => expect(fetcher).toHaveBeenCalledOnce());
    await vi.advanceTimersByTimeAsync(5000); expect(value.navigate).not.toHaveBeenCalled(); expect(value.states).toEqual([]);
  });
  it('does not poll the offline app or an unavailable version endpoint', async () => {
    const unused = vi.fn(); const disabled = monitorUIVersion({ assets: null, onState: vi.fn(), fetcher: unused }); watchers.push(disabled);
    await disabled.check(); expect(unused).not.toHaveBeenCalled();
    const value = watch(vi.fn(async () => response({}, 404)));
    await vi.waitFor(() => expect(value.fetcher).toHaveBeenCalledOnce());
    await vi.advanceTimersByTimeAsync(120000); window.dispatchEvent(new Event('online')); await value.watcher.check();
    expect(value.fetcher).toHaveBeenCalledOnce(); expect(value.navigate).not.toHaveBeenCalled();
  });
  it('drops a pending update after a failed recheck and never reloads when the edit is released offline', async () => {
    let dirty = true; let offline = false;
    listen(beforeUIRefreshEvent, event => { if (dirty) event.preventDefault(); });
    const value = watch(vi.fn(async () => offline ? response({}, 503) : response(version())));
    await waiting(value.states); await vi.advanceTimersByTimeAsync(3000); expect(value.navigate).not.toHaveBeenCalled();
    offline = true; await value.watcher.check(); dirty = false;
    await vi.advanceTimersByTimeAsync(5000); expect(value.navigate).not.toHaveBeenCalled(); expect(value.states.at(-1)).toBe('idle');
    offline = false; await value.watcher.check(); await vi.advanceTimersByTimeAsync(3000);
    expect(value.navigate).toHaveBeenCalledTimes(1);
  });
  it('restores a verified new bundle URL even when its version API is unavailable', async () => {
    window.history.replaceState(null, '', `/p/proj_one/docs/doc_one?${uiRefreshParameter}=${version(oldAssets).fingerprint}#message`);
    const value = watch(vi.fn(async () => { throw new TypeError('offline'); }));
    await vi.waitFor(() => expect(window.location.search).toBe(''));
    expect(window.location.pathname).toBe('/p/proj_one/docs/doc_one'); expect(window.location.hash).toBe('#message');
    expect(value.navigate).not.toHaveBeenCalled();
  });
  it('keeps same-version screens and removes only the verified cache-bypass parameter', async () => {
    window.history.replaceState(null, '', `/settings?next=settings&${uiRefreshParameter}=${version(oldAssets).fingerprint}#runtime`);
    sessionStorage.setItem('gdp.ui-refresh.v1', version(oldAssets).fingerprint);
    const value = watch(vi.fn(async () => response(version(oldAssets))));
    await vi.waitFor(() => expect(window.location.search).toBe('?next=settings'));
    expect(window.location.hash).toBe('#runtime'); expect(value.navigate).not.toHaveBeenCalled(); expect(value.states).toEqual([]);
    expect(sessionStorage.getItem('gdp.ui-refresh.v1')).toBeNull();
  });
  it('prevents a stale response reload loop and keeps an explicit retry behind the same guard', async () => {
    sessionStorage.setItem('gdp.ui-refresh.v1', version().fingerprint);
    const value = watch(); await waiting(value.states); await vi.advanceTimersByTimeAsync(2500);
    expect(value.states.at(-1)).toBe('manual'); expect(value.navigate).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(120000); expect(value.navigate).not.toHaveBeenCalled();
    let blocked = true; listen(beforeUIRefreshEvent, event => { if (blocked) event.preventDefault(); });
    await value.watcher.retry(); expect(value.navigate).not.toHaveBeenCalled();
    blocked = false; await value.watcher.retry(); expect(value.navigate).toHaveBeenCalledTimes(1);
  });
  it('does not auto reload when its loop-prevention record cannot be stored', async () => {
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => { throw new DOMException('storage disabled', 'SecurityError'); });
    const value = watch(); await waiting(value.states); await vi.advanceTimersByTimeAsync(2500);
    expect(value.states.at(-1)).toBe('manual'); expect(value.navigate).not.toHaveBeenCalled();
    await value.watcher.retry(); expect(value.navigate).toHaveBeenCalledTimes(1);
  });
  it('cancels in-flight reads and removes timers/listeners on unmount', async () => {
    let signal: AbortSignal | undefined;
    const value = watch(vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => { signal = init?.signal ?? undefined; return new Promise<Response>(() => {}); }));
    await vi.waitFor(() => expect(signal).toBeDefined()); value.watcher.stop(); expect(signal!.aborted).toBe(true);
    window.dispatchEvent(new Event('focus')); await vi.advanceTimersByTimeAsync(120000);
    expect(value.fetcher).toHaveBeenCalledOnce(); expect(value.navigate).not.toHaveBeenCalled(); expect(value.states).toEqual([]);
  });
});
