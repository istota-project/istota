import { afterEach, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/svelte';
vi.mock('$app/paths', () => ({ base: '/istota' }));
import NetworkRequestSettled from './NetworkRequestSettled.svelte';

afterEach(() => cleanup());

function settled(approved: string[], denied: string[]) {
  return {
    task_id: 7,
    subject: 'cron:release-watch',
    name: 'release-watch',
    job_id: 34,
    approved,
    denied,
  };
}

it('says what was approved, in the words the card used', () => {
  render(NetworkRequestSettled, { props: { settled: settled(['open', 'github.com'], []) } });
  expect(screen.getByRole('status').textContent).toMatch(
    /Network access for\s+release-watch: approved Full access, github\.com\./,
  );
  expect(screen.getByRole('link', { name: 'Open in Settings' }).getAttribute('href')).toBe(
    '/istota/settings/jobs?job=34',
  );
});

it('says what was denied', () => {
  render(NetworkRequestSettled, { props: { settled: settled([], ['pypi.org']) } });
  expect(screen.getByRole('status').textContent).toMatch(/denied pypi\.org\./);
});

it('says both when the decisions were mixed', () => {
  render(NetworkRequestSettled, {
    props: { settled: settled(['github.com'], ['skill:browse']) },
  });
  expect(screen.getByRole('status').textContent).toMatch(
    /approved github\.com; denied skill:browse\./,
  );
});
