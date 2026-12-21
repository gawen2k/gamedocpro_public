import { describe, expect, it } from 'vitest';
import { projectInitial, projectTone, relativeTime } from './projectDisplay';

describe('project display helpers', () => {
  it('formats relative opened times', () => {
    const now = Date.parse('2026-11-25T12:00:00Z');
    expect(relativeTime('2026-11-25T11:59:40Z', now)).toBe('방금');
    expect(relativeTime('2026-11-25T11:15:00Z', now)).toBe('45분 전');
    expect(relativeTime('2026-11-25T02:00:00Z', now)).toBe('10시간 전');
    expect(relativeTime('2026-11-24T10:00:00Z', now)).toBe('어제');
    expect(relativeTime('2026-11-20T12:00:00Z', now)).toBe('5일 전');
    expect(relativeTime('2026-11-04T12:00:00Z', now)).toBe('3주 전');
    expect(relativeTime('2026-08-25T12:00:00Z', now)).toBe('3개월 전');
    expect(relativeTime('nope', now)).toBe('시각 확인 불가');
  });
  it('derives tone from the fixed ID and the first character from the name', () => {
    expect(projectTone('proj_a')).toBe(projectTone('proj_a'));
    expect(projectTone('proj_a')).toBeGreaterThanOrEqual(0);
    expect(projectTone('proj_a')).toBeLessThan(8);
    expect(projectInitial('  별의 항해')).toBe('별');
    expect(projectInitial('quest')).toBe('Q');
  });
});
