import { describe, expect, it } from 'vitest';
import { calendarDisclosure, calendarWindow, daysAheadLabel } from './briefingSettings';

// The server's approval text says the same words: `calendar_window_words` in
// briefings/models.py. tests/test_briefing_source_grants.py holds this table
// against it and against the days actually read. Edit the two together.
const WINDOW_WORDS: [number, number, string][] = [
  [0, 1, 'the day of the run'],
  [0, 7, 'the day of the run and the 6 days after it'],
  [0, 14, 'the day of the run and the 13 days after it'],
  [0, 30, 'the day of the run and the 29 days after it'],
  [1, 1, 'the day before the run and the day of the run'],
  [1, 7, 'the day before the run, the day of the run and the 6 days after it'],
  [1, 14, 'the day before the run, the day of the run and the 13 days after it'],
  [1, 30, 'the day before the run, the day of the run and the 29 days after it'],
  [7, 1, 'the 7 days before the run and the day of the run'],
  [7, 7, 'the 7 days before the run, the day of the run and the 6 days after it'],
  [7, 14, 'the 7 days before the run, the day of the run and the 13 days after it'],
  [7, 30, 'the 7 days before the run, the day of the run and the 29 days after it'],
  [30, 1, 'the 30 days before the run and the day of the run'],
  [30, 7, 'the 30 days before the run, the day of the run and the 6 days after it'],
  [30, 14, 'the 30 days before the run, the day of the run and the 13 days after it'],
  [30, 30, 'the 30 days before the run, the day of the run and the 29 days after it'],
];

describe('calendar window', () => {
  it.each(WINDOW_WORDS)('names %i days back and %i ahead', (back, ahead, words) => {
    expect(calendarWindow(back, ahead)).toBe(words);
    expect(words).toContain(daysAheadLabel(ahead));
  });

  it('describes a config with no window as the server default', () => {
    expect(calendarDisclosure({})).toBe('time, title for the day of the run');
  });

  it('keeps the private-events note', () => {
    expect(calendarDisclosure({ lookahead_days: 7, include_private: true })).toBe(
      'time, title for the day of the run and the 6 days after it, private events included',
    );
  });
});
