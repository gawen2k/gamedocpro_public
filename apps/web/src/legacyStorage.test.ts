import { afterEach, describe, expect, it, vi } from 'vitest';
import { migrateLegacyStorage } from './legacyStorage';

afterEach(() => { localStorage.clear(); sessionStorage.clear(); });

describe('legacy storage key migration (ADR 0116)', () => {
  it('moves every parkd.* key to gdp.* once, including unsaved drafts and dynamic keys', () => {
    sessionStorage.setItem('parkd.project-draft.v1', '{"title":"초안"}');
    sessionStorage.setItem('parkd.service-operation.v1:user-1', '{"id":"op"}');
    localStorage.setItem('parkd.remembered-email.v1', 'a@example.invalid');
    localStorage.setItem('unrelated', 'keep');
    migrateLegacyStorage(sessionStorage);
    migrateLegacyStorage(localStorage);
    expect(sessionStorage.getItem('gdp.project-draft.v1')).toBe('{"title":"초안"}');
    expect(sessionStorage.getItem('gdp.service-operation.v1:user-1')).toBe('{"id":"op"}');
    expect(localStorage.getItem('gdp.remembered-email.v1')).toBe('a@example.invalid');
    expect(sessionStorage.getItem('parkd.project-draft.v1')).toBeNull();
    expect(localStorage.getItem('parkd.remembered-email.v1')).toBeNull();
    expect(localStorage.getItem('unrelated')).toBe('keep');
  });

  it('never overwrites a newer value already saved under the new key', () => {
    sessionStorage.setItem('parkd.project-draft.v1', 'old');
    sessionStorage.setItem('gdp.project-draft.v1', 'new');
    migrateLegacyStorage(sessionStorage);
    expect(sessionStorage.getItem('gdp.project-draft.v1')).toBe('new');
    expect(sessionStorage.getItem('parkd.project-draft.v1')).toBeNull();
  });

  it('keeps the old value when the new key cannot be written', () => {
    sessionStorage.setItem('parkd.project-draft.v1', 'draft');
    const setItem = vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => { throw new DOMException('quota', 'QuotaExceededError'); });
    migrateLegacyStorage(sessionStorage);
    setItem.mockRestore();
    expect(sessionStorage.getItem('parkd.project-draft.v1')).toBe('draft');
    expect(sessionStorage.getItem('gdp.project-draft.v1')).toBeNull();
  });
});
