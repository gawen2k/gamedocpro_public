import { afterEach, describe, expect, it } from 'vitest';
import { getLocale, intlLocale, setLocaleForTest, t } from './index';

afterEach(() => setLocaleForTest('ko'));

describe('t()', () => {
  it('returns the Korean source in ko mode, filling placeholders', () => {
    expect(getLocale()).toBe('ko');
    expect(t('다시 시도')).toBe('다시 시도');
    expect(t('총 {n}개', { n: 3 })).toBe('총 3개');
    expect(t('선택', undefined, 'optional')).toBe('선택');
    expect(intlLocale()).toBe('ko-KR');
  });
  it('uses the English catalog in en mode', () => {
    setLocaleForTest('en');
    expect(t('다시 시도')).toBe('Try again');
    expect(intlLocale()).toBe('en-US');
    expect(document.documentElement.lang).toBe('en');
  });
  it('picks the context variant and falls back to the plain entry', () => {
    setLocaleForTest('en');
    expect(t('선택')).toBe('Select');
    expect(t('선택', undefined, 'optional')).toBe('Optional');
    expect(t('선택', undefined, 'unknown-context')).toBe('Select');
  });
  it('handles English plural forms and keeps unknown placeholders', () => {
    setLocaleForTest('en');
    expect(t('전체 {count}개 파일 · {size} bytes', { count: 1, size: 5 })).toBe('1 file in total · 5 bytes');
    expect(t('전체 {count}개 파일 · {size} bytes', { count: 2, size: 5 })).toBe('2 files in total · 5 bytes');
  });
  it('returns the source for strings that have no translation', () => {
    setLocaleForTest('en');
    expect(t('번역되지 않은 문장')).toBe('번역되지 않은 문장');
  });
});

describe('installApiLanguage()', () => {
  it('adds Accept-Language to same-origin API calls only, once', async () => {
    const calls: { url: string; language: string | null }[] = [];
    const fake = (async (input: RequestInfo | URL, init?: RequestInit) => {
      calls.push({ url: String(input), language: new Headers(init?.headers).get('Accept-Language') });
      return new Response('{}');
    }) as typeof window.fetch;
    const saved = window.fetch;
    window.fetch = fake;
    try {
      const { installApiLanguage } = await import('./index');
      installApiLanguage(); installApiLanguage();
      setLocaleForTest('en');
      await window.fetch('/api/v1/config');
      await window.fetch('/api/v1/config', { headers: { 'Accept-Language': 'ko' } });
      await window.fetch('https://example.org/api/v1/x');
      await window.fetch('/assets/app.js');
      expect(calls.map(call => call.language)).toEqual(['en', 'ko', null, null]);
    } finally { window.fetch = saved; }
  });
});
