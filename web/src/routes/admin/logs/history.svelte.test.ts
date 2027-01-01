import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, cleanup, waitFor, fireEvent, screen } from '@testing-library/svelte';
import { tick } from 'svelte';
import { __history } from '../../../../vitest-stubs/app-navigation';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);
import {
  getAdminLogSources,
  getAdminLogPage,
  type AdminLogRecord,
  type AdminLogSource,
} from '$lib/api';
import Page from './+page.svelte';

const sources: AdminLogSource[] = ['app', 'tasks'].map((id) => ({
  id,
  label: id === 'app' ? 'Application' : 'Tasks',
  available: true,
  kind: id === 'app' ? 'file' : 'db',
  description: '',
  detail: '',
  time_basis: 'utc',
  path: null,
  bytes: 0,
  files: 0,
}));
const currentUrl = () => __history.entries[__history.index].url;

beforeEach(() => {
  vi.clearAllMocks();
  __history.reset('/istota/admin/logs/');
  vi.mocked(getAdminLogSources).mockResolvedValue({ sources });
  vi.mocked(getAdminLogPage).mockResolvedValue({
    records: [],
    next_before: null,
    tail_cursor: null,
    truncated: false,
  });
});
afterEach(cleanup);

describe('log source history', () => {
  it('pushes source picks and fetches the prior source on Back', async () => {
    render(Page);
    await waitFor(() => expect(getAdminLogPage).toHaveBeenCalledWith('app', expect.anything()));
    const trigger = screen.getByRole('button', { name: /^Log source(?: |$)/ });
    await fireEvent.pointerDown(trigger, { pointerType: 'mouse', button: 0 });
    await fireEvent.pointerUp(trigger, { pointerType: 'mouse', button: 0 });
    await fireEvent.click(trigger);
    const option = await screen.findByRole('option', { name: 'Tasks' });
    await fireEvent.pointerUp(option, { pointerType: 'mouse', button: 0 });
    await fireEvent.click(option);
    await waitFor(() => expect(getAdminLogPage).toHaveBeenCalledWith('tasks', expect.anything()));
    expect(currentUrl()).toBe('/istota/admin/logs/?source=tasks');
    expect(__history.entries).toHaveLength(2);
    vi.mocked(getAdminLogPage).mockClear();
    __history.back();
    await waitFor(() => expect(getAdminLogPage).toHaveBeenCalledWith('app', expect.anything()));
    expect(__history.entries).toHaveLength(2);
  });

  it('keeps the loaded source URL until sources arrive, then fetches it', async () => {
    __history.reset('/istota/admin/logs/?source=tasks');
    let finish!: (value: { sources: AdminLogSource[] }) => void;
    vi.mocked(getAdminLogSources).mockReturnValue(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    render(Page);
    await tick();
    expect(currentUrl()).toBe('/istota/admin/logs/?source=tasks');
    expect(getAdminLogPage).not.toHaveBeenCalled();
    finish({ sources });
    await waitFor(() => expect(getAdminLogPage).toHaveBeenCalledWith('tasks', expect.anything()));
    expect(getAdminLogPage).toHaveBeenCalledTimes(1);
    expect(__history.entries).toHaveLength(1);
  });

  it('opens on the task a link names, and drops it from the URL with the filter', async () => {
    __history.reset('/istota/admin/logs/?source=tasks&task=812');
    render(Page);
    await waitFor(() =>
      expect(getAdminLogPage).toHaveBeenCalledWith(
        'tasks',
        expect.objectContaining({ task_id: 812 }),
      ),
    );
    expect(getAdminLogPage).toHaveBeenCalledTimes(1);
    vi.mocked(getAdminLogPage).mockClear();
    await fireEvent.click(screen.getByRole('button', { name: /task 812/ }));
    await waitFor(() =>
      expect(getAdminLogPage).toHaveBeenCalledWith(
        'tasks',
        expect.not.objectContaining({ task_id: 812 }),
      ),
    );
    expect(currentUrl()).toBe('/istota/admin/logs/?source=tasks');
  });

  it('leads from a line to the page of its task', async () => {
    __history.reset('/istota/admin/logs/?source=tasks');
    vi.mocked(getAdminLogPage).mockResolvedValue({
      records: [
        {
          cursor: '1',
          timestamp: '2026-10-10T09:00:00',
          level: 'INFO',
          logger: null,
          message: 'Task completed',
          task_id: 812,
          user_id: 'dave',
          source_type: 'talk',
        } satisfies AdminLogRecord,
      ],
      next_before: null,
      tail_cursor: null,
      truncated: false,
    });
    render(Page);
    const link = await screen.findByRole('link', { name: 'Open task 812' });
    expect(link.getAttribute('href')).toMatch(/\/admin\/tasks\/\?task=812$/);
  });

  it('takes no task for the application log', async () => {
    __history.reset('/istota/admin/logs/?source=app&task=812');
    render(Page);
    await waitFor(() => expect(getAdminLogPage).toHaveBeenCalledTimes(1));
    expect(vi.mocked(getAdminLogPage).mock.calls[0][1]).not.toHaveProperty('task_id');
    expect(currentUrl()).toBe('/istota/admin/logs/?source=app');
  });

  it('replaces an unknown source with the app default', async () => {
    __history.reset('/istota/admin/logs/?source=missing');
    render(Page);
    await waitFor(() => expect(currentUrl()).toBe('/istota/admin/logs/?source=app'));
    expect(getAdminLogPage).toHaveBeenCalledWith('app', expect.anything());
    expect(__history.entries).toHaveLength(1);
  });
});

describe('a load that outlives the page', () => {
  it('does not open the live tail after unmount', async () => {
    const opened = vi.fn();
    vi.stubGlobal(
      'EventSource',
      class {
        constructor(url: string) {
          opened(url);
        }
        addEventListener() {}
        close() {}
      },
    );
    try {
      const { unmount } = render(Page);
      await waitFor(() => expect(getAdminLogPage).toHaveBeenCalledTimes(1));
      await fireEvent.click(await screen.findByRole('button', { name: 'Follow' }));

      let finish!: (value: Awaited<ReturnType<typeof getAdminLogPage>>) => void;
      vi.mocked(getAdminLogPage).mockReturnValue(
        new Promise((resolve) => {
          finish = resolve;
        }),
      );
      await fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
      expect(getAdminLogPage).toHaveBeenCalledTimes(2);
      unmount();
      finish({ records: [], next_before: null, tail_cursor: 'app.log:10', truncated: false });
      await new Promise((resolve) => setTimeout(resolve, 0));
      await tick();
      expect(opened).not.toHaveBeenCalled();
    } finally {
      vi.unstubAllGlobals();
    }
  });
});

describe('the log pane', () => {
  const record = (n: number): AdminLogRecord => ({
    cursor: `app.log:${n}`,
    timestamp: null,
    level: 'INFO',
    logger: 'istota',
    message: `line ${n}`,
    task_id: null,
    user_id: null,
    source_type: null,
  });

  it('offers Jump to latest once scrolled up, and holds the place on Load older', async () => {
    vi.mocked(getAdminLogPage).mockResolvedValueOnce({
      records: [record(2), record(3)],
      next_before: 'app.log:2',
      tail_cursor: 'app.log:3',
      truncated: false,
    });
    render(Page);
    const pane = await screen.findByRole('log', { name: 'Log entries' });
    await screen.findByText('line 3');
    let height = 1000;
    Object.defineProperty(pane, 'scrollHeight', { configurable: true, get: () => height });
    Object.defineProperty(pane, 'clientHeight', { configurable: true, value: 100 });

    pane.scrollTop = 300;
    await fireEvent.scroll(pane);
    const jump = await screen.findByRole('button', { name: 'Jump to latest' });

    // Older records add 400px above the 300px offset the reader was at.
    vi.mocked(getAdminLogPage).mockImplementationOnce(async () => {
      height = 1400;
      return { records: [record(1)], next_before: null, tail_cursor: null, truncated: false };
    });
    await fireEvent.click(screen.getByRole('button', { name: 'Load older' }));
    await screen.findByText('line 1');
    await waitFor(() => expect(pane.scrollTop).toBe(700));

    await fireEvent.click(jump);
    expect(pane.scrollTop).toBe(1400);
    await fireEvent.scroll(pane);
    await waitFor(() =>
      expect(screen.queryByRole('button', { name: 'Jump to latest' })).toBeNull(),
    );
  });
});
