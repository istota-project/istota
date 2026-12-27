import { describe, expect, it } from 'vitest';
import { cronWords } from './cronWords';

describe('cronWords', () => {
  it.each([
    ['0 7 * * *', 'Every day at 07:00'],
    ['0 7 * * 1-5', 'Weekdays at 07:00'],
    ['30 9 * * mon-fri', 'Weekdays at 09:30'],
    ['0 10 * * 0,6', 'Weekends at 10:00'],
    ['0 10 * * 6-7', 'Weekends at 10:00'],
    ['0 9 * * 1', 'Mondays at 09:00'],
    ['0 9 * * 7', 'Sundays at 09:00'],
    ['0 9 * * 4,1', 'Mondays and Thursdays at 09:00'],
    ['0 9 * * 0-6', 'Every day at 09:00'],
    ['50 5,17 * * *', 'Every day at 05:50 and 17:50'],
    ['0 18,6,12 * * *', 'Every day at 06:00, 12:00 and 18:00'],
    ['0 8 1 * *', 'The 1st of the month at 08:00'],
    ['0 8 2,11,23 * *', 'The 2nd, 11th and 23rd of the month at 08:00'],
    ['0 * * * *', 'Every hour'],
    ['*/15 * * * *', 'Every 15 minutes'],
    ['0 */4 * * *', 'Every 4 hours'],
    ['  0  7 * * *  ', 'Every day at 07:00'],
  ])('says %s as "%s"', (cron, words) => {
    expect(cronWords(cron)).toBe(words);
  });

  it.each([
    // Both day fields: cron runs on either.
    '0 7 1 * 1',
    // Steps that do not divide the hour or the day repeat unevenly.
    '*/25 * * * *',
    '0 */5 * * *',
    '0 7 * 1 *',
    '0,30 7 * * *',
    '0 7-9 * * *',
    '0 7 * * 5-1',
    '0 7 * * 1#2',
    '0 25 * * *',
    '0 7 * * 8',
    '0 7 * *',
    '@daily',
    '',
  ])('leaves %j to be shown as it is', (cron) => {
    expect(cronWords(cron)).toBeNull();
  });
});
