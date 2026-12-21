export const beforeUIRefreshEvent = 'gdp:before-ui-refresh';
export const uiRefreshParameter = '__parkd_ui';
const attemptKey = 'gdp.ui-refresh.v1';
const assetPath = /^\/assets\/(?:[A-Za-z0-9_-][A-Za-z0-9_.-]*\/)*[A-Za-z0-9_-][A-Za-z0-9_.-]*$/;
const hashPattern = /^[a-f0-9]{64}$/;
export type UIVersion = { schema_version: 1; assets: string[]; fingerprint: string };
export type UIRefreshState = 'idle' | 'waiting' | 'manual' | 'reloading';

function validAsset(value: unknown): value is string {
  return typeof value === 'string' && value.length <= 512 && assetPath.test(value) && /\.(js|css)$/.test(value);
}

/** Capture only the original entry assets, before React loads additional chunks. */
export function loadedUIAssets(source: Document): string[] | null {
  const assets = new Set<string>(); let moduleFound = false;
  for (const element of source.querySelectorAll('script[src], link[href]')) {
    const module = element.tagName === 'SCRIPT' && element.getAttribute('type')?.trim().toLowerCase() === 'module';
    const stylesheet = element.tagName === 'LINK' && element.getAttribute('rel')?.toLowerCase().split(/[\t\n\f\r ]+/).includes('stylesheet');
    if (!module && !stylesheet) continue;
    const value = element.getAttribute(module ? 'src' : 'href')?.trim();
    if (!value?.startsWith('/assets/')) continue;
    if (!validAsset(value) || !value.endsWith(module ? '.js' : '.css')) return null;
    assets.add(value); moduleFound ||= module;
  }
  return moduleFound && assets.size <= 128 ? [...assets].sort() : null;
}

export async function uiFingerprint(assets: string[]): Promise<string> {
  const bytes = new TextEncoder().encode(JSON.stringify(assets));
  const digest = await crypto.subtle.digest('SHA-256', bytes);
  return [...new Uint8Array(digest)].map(byte => byte.toString(16).padStart(2, '0')).join('');
}

export async function validateUIVersion(value: unknown): Promise<UIVersion | null> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
  const item = value as Record<string, unknown>;
  if (Object.keys(item).sort().join(',') !== 'assets,fingerprint,schema_version' || item.schema_version !== 1 || !Array.isArray(item.assets)
      || !item.assets.length || item.assets.length > 128 || !item.assets.every(validAsset)
      || !item.assets.some(asset => asset.endsWith('.js')) || typeof item.fingerprint !== 'string' || !hashPattern.test(item.fingerprint)) return null;
  const assets = [...new Set(item.assets)].sort();
  if (JSON.stringify(assets) !== JSON.stringify(item.assets) || await uiFingerprint(assets) !== item.fingerprint) return null;
  return { schema_version: 1, assets, fingerprint: item.fingerprint };
}

type Options = {
  assets: string[] | null;
  onState: (state: UIRefreshState) => void;
  onLocationCleaned?: () => void;
  fetcher?: typeof fetch;
  navigate?: (href: string) => void;
};

/** Server failures never reload the page or block local work. */
export function monitorUIVersion({ assets, onState, onLocationCleaned, fetcher = fetch, navigate = href => window.location.replace(href) }: Options) {
  let stopped = false; let disabled = !assets; let checking = false; let started = false;
  let current: string | null = null; let target: UIVersion | null = null;
  let verifiedAt = 0;
  let active: AbortController | null = null; let composing = false; let lastActivity = Date.now();
  let inFlight: Promise<void> | null = null;
  let state: UIRefreshState = 'idle';
  let retryTimer: number | null = null;
  const show = (next: UIRefreshState) => {
    if (stopped || next === state) return;
    state = next;
    if (next === 'waiting' && retryTimer === null) retryTimer = window.setInterval(() => attempt(), 1000);
    else if (next !== 'waiting' && retryTimer !== null) { window.clearInterval(retryTimer); retryTimer = null; }
    onState(next);
  };
  const ready = assets ? uiFingerprint(assets).then(value => { current = value; if (!stopped) cleanLocation(); }).catch(() => { disabled = true; }) : Promise.resolve();

  function cleanLocation() {
    const url = new URL(window.location.href);
    if (current && url.searchParams.get(uiRefreshParameter) === current) {
      url.searchParams.delete(uiRefreshParameter); window.history.replaceState(window.history.state, '', url.href); onLocationCleaned?.();
    }
  }

  function invalidate() { target = null; show('idle'); }

  function attempt(manual = false) {
    if (stopped || disabled || started || checking || !current || !target) return;
    if (Date.now() - verifiedAt > 15000) { void check(); return; }
    if (navigator.onLine === false || document.visibilityState === 'hidden' || composing || (!manual && Date.now() - lastActivity < 2000)
        || document.querySelector('dialog[open], [aria-modal="true"], .project-backup-panel:not([hidden])')) { show('waiting'); return; }
    const detail = { reason: 'ui-version-refresh', href: window.location.href };
    if (!window.dispatchEvent(new CustomEvent(beforeUIRefreshEvent, { cancelable: true, detail }))
        || !window.dispatchEvent(new CustomEvent('gdp:before-navigate', { cancelable: true, detail }))
        || !window.dispatchEvent(new Event('beforeunload', { cancelable: true }))) { show('waiting'); return; }
    try {
      const previous = sessionStorage.getItem(attemptKey);
      if (!manual && previous !== null && previous !== current) { show('manual'); return; }
      sessionStorage.setItem(attemptKey, target.fingerprint);
      if (sessionStorage.getItem(attemptKey) !== target.fingerprint) throw new Error('Refresh attempt was not retained');
    } catch { if (!manual) { show('manual'); return; } }
    const destination = new URL(window.location.href);
    destination.searchParams.set(uiRefreshParameter, target.fingerprint);
    started = true; show('reloading');
    try { navigate(destination.href); } catch { started = false; show('manual'); }
  }

  async function check() {
    if (!inFlight) inFlight = readLatest();
    const pending = inFlight;
    try { await pending; } finally { if (inFlight === pending) inFlight = null; }
  }

  async function readLatest() {
    await ready;
    if (stopped || disabled || started || checking || !current || navigator.onLine === false || document.visibilityState === 'hidden') return;
    checking = true; const controller = new AbortController(); active = controller;
    const timeout = window.setTimeout(() => controller.abort(), 10000);
    try {
      const response = await fetcher(`/api/v1/ui-version?check=${Date.now()}`, {
        method: 'GET', cache: 'no-store', credentials: 'same-origin', redirect: 'error', signal: controller.signal,
        headers: { Accept: 'application/json' },
      });
      if (response.status === 404 || response.status === 405) { disabled = true; invalidate(); return; }
      if (!response.ok || !response.headers.get('content-type')?.toLowerCase().startsWith('application/json')) { invalidate(); return; }
      const text = await response.text(); if (text.length > 131072) { invalidate(); return; }
      const latest = await validateUIVersion(JSON.parse(text));
      if (stopped) return;
      if (controller.signal.aborted || !latest) { invalidate(); return; }
      verifiedAt = Date.now();
      if (latest.fingerprint === current) {
        target = null; show('idle');
        try { if (sessionStorage.getItem(attemptKey) === current) sessionStorage.removeItem(attemptKey); } catch { /* No storage is needed for an unchanged page. */ }
        cleanLocation();
      } else { target = latest; show('waiting'); }
    } catch { invalidate(); }
    finally { window.clearTimeout(timeout); if (active === controller) active = null; checking = false; attempt(); }
  }

  const activity = () => { lastActivity = Date.now(); };
  const compositionStart = () => { composing = true; activity(); };
  const compositionEnd = () => { composing = false; activity(); };
  const resumed = () => { void check(); };
  const offline = () => { active?.abort(); invalidate(); };
  const events = ['pointerdown', 'keydown', 'input', 'change'] as const;
  if (!disabled) {
    for (const event of events) window.addEventListener(event, activity, true);
    window.addEventListener('compositionstart', compositionStart, true); window.addEventListener('compositionend', compositionEnd, true);
    window.addEventListener('focus', resumed); window.addEventListener('online', resumed); window.addEventListener('offline', offline); document.addEventListener('visibilitychange', resumed);
  }
  const poll = disabled ? null : window.setInterval(() => { void check(); }, 60000);
  void check();
  return {
    check,
    retry: async () => { await check(); attempt(true); },
    stop: () => {
      stopped = true; active?.abort(); if (poll !== null) window.clearInterval(poll); if (retryTimer !== null) window.clearInterval(retryTimer);
      for (const event of events) window.removeEventListener(event, activity, true);
      window.removeEventListener('compositionstart', compositionStart, true); window.removeEventListener('compositionend', compositionEnd, true);
      window.removeEventListener('focus', resumed); window.removeEventListener('online', resumed); window.removeEventListener('offline', offline); document.removeEventListener('visibilitychange', resumed);
    },
  };
}
