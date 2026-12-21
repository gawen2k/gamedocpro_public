// ADR 0116: browser storage keys moved from the legacy `parkd.` prefix to `gdp.`.
// This runs once per page load before any other module reads storage, so drafts,
// pending saves and preferences survive the rename. A value is copied only when the
// new key is still empty, and the old key is removed only after the new key holds a value.
export const legacyStoragePrefix = 'parkd.';
export const storagePrefix = 'gdp.';

export function migrateLegacyStorage(storage: Storage): void {
  const legacy: string[] = [];
  for (let index = 0; index < storage.length; index += 1) {
    const key = storage.key(index);
    if (key !== null && key.startsWith(legacyStoragePrefix)) legacy.push(key);
  }
  for (const key of legacy) {
    const value = storage.getItem(key);
    if (value === null) continue;
    const next = storagePrefix + key.slice(legacyStoragePrefix.length);
    try {
      if (storage.getItem(next) === null) storage.setItem(next, value);
      if (storage.getItem(next) !== null) storage.removeItem(key);
    } catch {
      // Quota or privacy mode: keep the old value so nothing is lost.
    }
  }
}

function migrateAll(): void {
  for (const name of ['localStorage', 'sessionStorage'] as const) {
    try {
      const storage = window[name];
      if (storage) migrateLegacyStorage(storage);
    } catch {
      // Storage can be unavailable (privacy mode); the app already falls back to memory.
    }
  }
}

if (typeof window !== 'undefined') migrateAll();
