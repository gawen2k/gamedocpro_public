import { intlLocale, t } from './i18n';

export class ApiError extends Error {
  /** Server error code and structured details (for example linked_files_required paths), when sent. */
  code: string | null = null;
  details: unknown = null;
  constructor(message: string, public status: number) {
    super(message);
    this.name = 'ApiError';
  }
}

export function apiMessage(error: unknown): string {
  return error instanceof ApiError ? error.message : t('요청을 처리하지 못했습니다. 다시 시도해 주세요.');
}

export function formatDate(value: string | null): string {
  if (!value) return t('기록 없음');
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? t('기록 없음') : new Intl.DateTimeFormat(intlLocale(), {
    dateStyle: 'medium', timeStyle: 'short',
  }).format(date);
}

/** The path without trailing slashes, so `/settings/` and `/settings` open the same page. */
export function normalizePath(path: string): string {
  return path.replace(/\/+$/, '') || '/';
}
