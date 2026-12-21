import { useCallback, useEffect, useState, type CSSProperties } from 'react';

export const SIDEBAR_WIDTH_STORAGE_KEY = 'gdp.sidebar-width.v1';
export const DEFAULT_SIDEBAR_WIDTH = 252;
export const MIN_SIDEBAR_WIDTH = 180;
export const MIN_MAIN_WIDTH = 320;
export const MOBILE_BREAKPOINT = 760;

/** Maximum sidebar width that keeps the main area visible inside the viewport. */
export function maxSidebarWidth(viewportWidth: number): number {
  if (!Number.isFinite(viewportWidth) || viewportWidth <= MOBILE_BREAKPOINT) return DEFAULT_SIDEBAR_WIDTH;
  return Math.max(DEFAULT_SIDEBAR_WIDTH, Math.min(Math.floor(viewportWidth * 0.6), viewportWidth - MIN_MAIN_WIDTH));
}

/**
 * Validates a saved or current width against the viewport. If it is invalid or would
 * leave the screen bounds, resets to `DEFAULT_SIDEBAR_WIDTH`.
 */
export function normalizeSidebarWidth(width: number, viewportWidth: number): number {
  if (!Number.isFinite(width)) return DEFAULT_SIDEBAR_WIDTH;
  const rounded = Math.round(width);
  if (rounded < MIN_SIDEBAR_WIDTH || rounded > maxSidebarWidth(viewportWidth)) return DEFAULT_SIDEBAR_WIDTH;
  return rounded;
}

/** Clamps a live drag target width within valid bounds for the current viewport. */
export function clampSidebarWidth(width: number, viewportWidth: number): number {
  if (!Number.isFinite(width)) return DEFAULT_SIDEBAR_WIDTH;
  return Math.max(MIN_SIDEBAR_WIDTH, Math.min(Math.round(width), maxSidebarWidth(viewportWidth)));
}

export function saveSidebarWidth(width: number): void {
  try { localStorage.setItem(SIDEBAR_WIDTH_STORAGE_KEY, String(Math.round(width))); } catch { /* browser-only cache */ }
}

export function readSidebarWidth(viewportWidth: number): number {
  try {
    const raw = localStorage.getItem(SIDEBAR_WIDTH_STORAGE_KEY);
    if (raw === null) return DEFAULT_SIDEBAR_WIDTH;
    const parsed = Number(raw);
    const normalized = normalizeSidebarWidth(parsed, viewportWidth);
    if (!Number.isFinite(parsed) || Math.round(parsed) !== normalized) saveSidebarWidth(normalized);
    return normalized;
  } catch {
    return DEFAULT_SIDEBAR_WIDTH;
  }
}

export interface SidebarResizeState {
  width: number;
  resizing: boolean;
  setResizing: (active: boolean) => void;
  previewWidth: (next: number) => number;
  commitWidth: (next: number) => number;
  resetWidth: () => void;
  layoutStyle: CSSProperties;
}

/**
 * Manages the resizable left sidebar width, persists it in localStorage,
 * and resets to the default width whenever it falls outside the viewport bounds.
 */
export function useSidebarWidth(): SidebarResizeState {
  const [width, setWidth] = useState<number>(() => readSidebarWidth(typeof window === 'undefined' ? 1280 : window.innerWidth));
  const [resizing, setResizing] = useState(false);

  useEffect(() => {
    const onResize = () => {
      setWidth(current => {
        const normalized = normalizeSidebarWidth(current, window.innerWidth);
        if (normalized !== current) saveSidebarWidth(normalized);
        return normalized;
      });
    };
    window.addEventListener('resize', onResize);
    return () => window.removeEventListener('resize', onResize);
  }, []);

  const previewWidth = useCallback((next: number) => {
    const clamped = clampSidebarWidth(next, typeof window === 'undefined' ? 1280 : window.innerWidth);
    setWidth(clamped);
    return clamped;
  }, []);

  const commitWidth = useCallback((next: number) => {
    const clamped = clampSidebarWidth(next, typeof window === 'undefined' ? 1280 : window.innerWidth);
    setWidth(clamped);
    saveSidebarWidth(clamped);
    return clamped;
  }, []);

  const resetWidth = useCallback(() => {
    setWidth(DEFAULT_SIDEBAR_WIDTH);
    saveSidebarWidth(DEFAULT_SIDEBAR_WIDTH);
  }, []);

  const layoutStyle = { '--sidebar-width': `${width}px` } as CSSProperties;
  return { width, resizing, setResizing, previewWidth, commitWidth, resetWidth, layoutStyle };
}
