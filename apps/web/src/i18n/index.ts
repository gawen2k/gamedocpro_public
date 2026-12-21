// Minimal gettext-style i18n. The Korean source string is the key: `t('저장했습니다')` returns the Korean text
// as written in Korean mode and the English catalog entry in English mode. English is the default.
// The language is fixed for the lifetime of a page load; switching it saves the choice and reloads.
export type Locale = 'en' | 'ko';
export const localeStorageKey = 'gdp.locale';
export const locales: readonly Locale[] = ['en', 'ko'];

function readStored(): Locale {
  try { return window.localStorage.getItem(localeStorageKey) === 'ko' ? 'ko' : 'en'; } catch { return 'en'; }
}

let current: Locale = readStored();
const shards = import.meta.glob<{ default: Record<string, string> }>('./en/*.ts', { eager: true });
export const englishCatalog: Record<string, string> = Object.assign({}, ...Object.values(shards).map(shard => shard.default));

export function getLocale(): Locale { return current; }
/** BCP 47 tag for Intl formatting that follows the interface language. */
export function intlLocale(): string { return current === 'ko' ? 'ko-KR' : 'en-US'; }

/** Test hook: change the active language without reloading. */
export function setLocaleForTest(next: Locale): void { current = next; applyDocumentLanguage(); }

const koreanTitle = 'GameDocPro · 게임 기획 작업 공간';
const koreanDescription = '게임 기획 문서, 데이터 시트, 참고 자료를 한곳에. 내 컴퓨터에서 프로젝트를 시작하세요.';
const initialTitle = typeof document === 'undefined' ? '' : document.title;
const initialDescription = typeof document === 'undefined' ? '' : document.querySelector('meta[name="description"]')?.getAttribute('content') ?? '';

/** index.html carries the English page metadata; Korean mode swaps in the Korean title and description. */
export function applyDocumentLanguage(): void {
  if (typeof document === 'undefined') return;
  document.documentElement.lang = current;
  document.title = current === 'ko' ? koreanTitle : initialTitle;
  document.querySelector('meta[name="description"]')?.setAttribute('content', current === 'ko' ? koreanDescription : initialDescription);
}

/** Persist the choice and reload so every screen starts in the chosen language. */
export function switchLocale(next: Locale): void {
  if (next === current) return;
  try { window.localStorage.setItem(localeStorageKey, next); } catch { /* the choice just will not persist */ }
  window.location.reload();
}

type Params = Record<string, string | number>;
// `{n|row|rows}` picks the first form when n is 1, otherwise the second (English only).
const pluralPattern = /\{(\w+)\|([^|}]*)\|([^}]*)\}/g;
const placeholderPattern = /\{(\w+)\}/g;

function fill(template: string, params?: Params): string {
  if (!params) return template;
  return template
    .replace(pluralPattern, (whole, name: string, one: string, many: string) => (name in params ? (Number(params[name]) === 1 ? one : many) : whole))
    .replace(placeholderPattern, (whole, name: string) => (name in params ? String(params[name]) : whole));
}

/**
 * Translate a UI string. `source` is the Korean original; `{name}` placeholders are filled from `params`.
 * `context` disambiguates short Korean words whose English differs by place (catalog key `source\u0004context`).
 * Korean mode ignores it and returns the source.
 */
export function t(source: string, params?: Params, context?: string): string {
  if (current === 'ko') return fill(source, params);
  const translated = (context ? englishCatalog[`${source}\u0004${context}`] : undefined) ?? englishCatalog[source] ?? source;
  return fill(translated, params);
}

/**
 * Ask the server for answers in the interface language. Wraps `fetch` once so that every same-origin `/api/` call
 * carries `Accept-Language` (the server translates its error messages for `en`; without the header it answers Korean).
 */
export function installApiLanguage(): void {
  const marker = '__gdpLanguageFetch';
  const original = window.fetch as typeof window.fetch & { [marker]?: boolean };
  if (original[marker]) return;
  const wrapped: typeof window.fetch = (input, init) => {
    const target = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
    const url = new URL(target, window.location.href);
    if (url.origin !== window.location.origin || !url.pathname.startsWith('/api/')) return original(input, init);
    const headers = new Headers(init?.headers ?? (typeof input === 'object' && 'headers' in input ? input.headers : undefined));
    if (!headers.has('Accept-Language')) headers.set('Accept-Language', current);
    return original(input, { ...init, headers });
  };
  (wrapped as typeof window.fetch & { [marker]?: boolean })[marker] = true;
  window.fetch = wrapped;
}

applyDocumentLanguage();
