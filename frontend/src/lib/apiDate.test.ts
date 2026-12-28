import { describe, expect, it } from 'vitest';
import { apiDate } from './apiDate';

describe('apiDate', () => {
  it.each([
    '2026-12-28T19:20:03.862088',
    '2026-12-28 19:20:03.862088',
    '2026-12-28T19:20:03.862Z',
    '2026-12-28T14:20:03.862-05:00',
  ])('reads %s as the same moment in every time zone', (value) => {
    expect(apiDate(value).toISOString()).toBe('2026-12-28T19:20:03.862Z');
  });

  it('leaves a plain date and unusable input as Date does', () => {
    expect(apiDate('2026-12-28').toISOString()).toBe('2026-12-28T00:00:00.000Z');
    expect(Number.isNaN(apiDate('soon').getTime())).toBe(true);
  });
});
