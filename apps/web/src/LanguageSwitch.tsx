import { getLocale, switchLocale, type Locale } from './i18n';

// i18n-ignore: language names are always shown in their own language
const labels: Record<Locale, string> = { en: 'English', ko: '한국어' };

/** Language names are shown in their own language on purpose, so they stay readable after a wrong switch. */
export default function LanguageSwitch({ className }: { className?: string }) {
  const active = getLocale();
  return <div className={className ? `language-switch ${className}` : 'language-switch'} role="group" aria-label="Language">
    {(['en', 'ko'] as const).map(locale => <button key={locale} type="button" lang={locale} aria-pressed={active === locale} onClick={() => switchLocale(locale)}>{labels[locale]}</button>)}
  </div>;
}
