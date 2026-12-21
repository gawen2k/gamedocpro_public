import { afterEach, describe, expect, it } from 'vitest';
import {
  clampSidebarWidth, DEFAULT_SIDEBAR_WIDTH, maxSidebarWidth, MIN_SIDEBAR_WIDTH,
  normalizeSidebarWidth, readSidebarWidth, saveSidebarWidth, SIDEBAR_WIDTH_STORAGE_KEY,
} from './sidebarWidth';

afterEach(() => { localStorage.clear(); });

describe('sidebar width cache and viewport bounds', () => {
  it('returns the default width when nothing is cached and persists valid widths', () => {
    expect(readSidebarWidth(1440)).toBe(DEFAULT_SIDEBAR_WIDTH);
    saveSidebarWidth(340);
    expect(localStorage.getItem(SIDEBAR_WIDTH_STORAGE_KEY)).toBe('340');
    expect(readSidebarWidth(1440)).toBe(340);
  });

  it('resets to the default width when a cached width exceeds the viewport or is below minimum', () => {
    saveSidebarWidth(540);
    // Valid on a wide desktop screen.
    expect(readSidebarWidth(1440)).toBe(540);
    // Out of bounds on a narrower 800px screen (max is 480px) → resets to default and updates cache.
    expect(maxSidebarWidth(800)).toBe(480);
    expect(readSidebarWidth(800)).toBe(DEFAULT_SIDEBAR_WIDTH);
    expect(localStorage.getItem(SIDEBAR_WIDTH_STORAGE_KEY)).toBe(String(DEFAULT_SIDEBAR_WIDTH));

    localStorage.setItem(SIDEBAR_WIDTH_STORAGE_KEY, '9999');
    expect(readSidebarWidth(1440)).toBe(DEFAULT_SIDEBAR_WIDTH);

    localStorage.setItem(SIDEBAR_WIDTH_STORAGE_KEY, '40');
    expect(readSidebarWidth(1440)).toBe(DEFAULT_SIDEBAR_WIDTH);

    localStorage.setItem(SIDEBAR_WIDTH_STORAGE_KEY, 'not-a-number');
    expect(readSidebarWidth(1440)).toBe(DEFAULT_SIDEBAR_WIDTH);
  });

  it('clamps live drag widths within [MIN_SIDEBAR_WIDTH, maxSidebarWidth] and normalizes out-of-range values to default', () => {
    expect(clampSidebarWidth(100, 1440)).toBe(MIN_SIDEBAR_WIDTH);
    expect(clampSidebarWidth(1200, 1440)).toBe(maxSidebarWidth(1440));
    expect(clampSidebarWidth(310.6, 1440)).toBe(311);
    expect(normalizeSidebarWidth(MIN_SIDEBAR_WIDTH - 1, 1440)).toBe(DEFAULT_SIDEBAR_WIDTH);
    expect(normalizeSidebarWidth(maxSidebarWidth(1000) + 1, 1000)).toBe(DEFAULT_SIDEBAR_WIDTH);
  });
});
