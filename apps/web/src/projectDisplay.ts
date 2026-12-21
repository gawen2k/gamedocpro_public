import { t } from './i18n';

/** Relative "opened" time in Korean; the exact time stays in the title tooltip. */
export function relativeTime(iso: string, now = Date.now()): string {
  const then = Date.parse(iso);
  if (Number.isNaN(then)) return t('시각 확인 불가');
  const minutes = Math.floor((now - then) / 60000);
  if (minutes < 1) return t('방금');
  if (minutes < 60) return t('{minutes}분 전', { minutes });
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return t('{hours}시간 전', { hours });
  const days = Math.floor(hours / 24);
  if (days === 1) return t('어제');
  if (days < 7) return t('{days}일 전', { days });
  if (days < 30) return t('{weeks}주 전', { weeks: Math.floor(days / 7) });
  if (days < 365) return t('{months}개월 전', { months: Math.floor(days / 30) });
  return t('{years}년 전', { years: Math.floor(days / 365) });
}

/** Stable color slot (0-7) from the fixed project ID, not from the title. */
export function projectTone(id: string): number {
  let hash = 0;
  for (const char of id) hash = (hash * 31 + char.codePointAt(0)!) >>> 0;
  return hash % 8;
}

export function projectInitial(name: string): string {
  return Array.from(name.trim())[0]?.toLocaleUpperCase('ko') ?? '?';
}
