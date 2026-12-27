/**
 * A cron expression in words, "Weekdays at 07:00", for the shapes people
 * schedule by. Null for anything else, so a caller shows the expression itself
 * rather than words that are only nearly right.
 */

const DAY_NAMES = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday'];
const DAY_ABBREVIATIONS = ['sun', 'mon', 'tue', 'wed', 'thu', 'fri', 'sat'];

function wholeNumber(text: string, min: number, max: number): number | null {
  if (!/^\d{1,2}$/.test(text)) return null;
  const value = Number(text);
  return value >= min && value <= max ? value : null;
}

/** A comma-separated list of plain numbers, or null if any part is not one. */
function numberList(text: string, min: number, max: number): number[] | null {
  const values: number[] = [];
  for (const part of text.split(',')) {
    const value = wholeNumber(part, min, max);
    if (value === null) return null;
    if (!values.includes(value)) values.push(value);
  }
  return values.sort((a, b) => a - b);
}

function joined(parts: string[]): string {
  if (parts.length < 2) return parts.join('');
  return `${parts.slice(0, -1).join(', ')} and ${parts[parts.length - 1]}`;
}

function ordinal(day: number): string {
  if (day >= 11 && day <= 13) return `${day}th`;
  return `${day}${{ 1: 'st', 2: 'nd', 3: 'rd' }[day % 10] ?? 'th'}`;
}

function weekday(text: string): number | null {
  const named = DAY_ABBREVIATIONS.indexOf(text.toLowerCase());
  if (named >= 0) return named;
  return wholeNumber(text, 0, 7);
}

/** The days a day-of-week field names, 0 for Sunday, in week order from Monday. */
function weekdays(field: string): number[] | null {
  const days = new Set<number>();
  for (const part of field.split(',')) {
    const ends = part.split('-');
    if (ends.length > 2) return null;
    const first = weekday(ends[0]);
    const last = weekday(ends[ends.length - 1]);
    if (first === null || last === null || last < first) return null;
    for (let day = first; day <= last; day += 1) days.add(day % 7);
  }
  return [...days].sort((a, b) => ((a + 6) % 7) - ((b + 6) % 7));
}

function daysText(field: string): string | null {
  if (field === '*') return 'Every day';
  const days = weekdays(field);
  if (!days) return null;
  if (days.length === 7) return 'Every day';
  const key = days.join(',');
  if (key === '1,2,3,4,5') return 'Weekdays';
  if (key === '6,0') return 'Weekends';
  return joined(days.map((day) => `${DAY_NAMES[day]}s`));
}

export function cronWords(cron: string): string | null {
  const fields = cron.trim().split(/\s+/);
  if (fields.length !== 5) return null;
  const [minute, hour, dayOfMonth, month, dayOfWeek] = fields;
  if (month !== '*') return null;

  if (dayOfMonth === '*' && dayOfWeek === '*') {
    if (minute === '0' && hour === '*') return 'Every hour';
    const minutes = minute.match(/^\*\/(\d{1,2})$/);
    if (minutes && hour === '*') {
      const step = Number(minutes[1]);
      // Past a step that divides the hour, the gap at the turn of the hour is shorter.
      return step > 1 && step < 60 && 60 % step === 0 ? `Every ${step} minutes` : null;
    }
    const hours = hour.match(/^\*\/(\d{1,2})$/);
    if (hours && minute === '0') {
      const step = Number(hours[1]);
      return step > 1 && step < 24 && 24 % step === 0 ? `Every ${step} hours` : null;
    }
  }

  const at = wholeNumber(minute, 0, 59);
  const hours = numberList(hour, 0, 23);
  if (at === null || !hours) return null;
  const two = (value: number) => String(value).padStart(2, '0');
  const times = joined(hours.map((value) => `${two(value)}:${two(at)}`));

  if (dayOfMonth !== '*') {
    // Cron runs on either field when both are set, which no short phrase says.
    if (dayOfWeek !== '*') return null;
    const dates = numberList(dayOfMonth, 1, 31);
    return dates ? `The ${joined(dates.map(ordinal))} of the month at ${times}` : null;
  }
  const days = daysText(dayOfWeek);
  return days ? `${days} at ${times}` : null;
}
