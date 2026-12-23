/**
 * #1414: what the settings page opens for an address. A briefing just made was
 * shown as "No briefings yet", or as another briefing's editor, because the
 * page had not read the lists again; and any name it did not know opened the
 * first briefing under the address of another.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { headerSave } from '@minot/ui/stores/headerSave';
import { get } from 'svelte/store';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import { selectName } from '$lib/test/select';
import type { User, UserBriefingRow } from '$lib/api';

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
const notices = vi.hoisted(() => ({ notifyError: vi.fn() }));
vi.mock('@minot/ui/stores/notices', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@minot/ui/stores/notices')>()),
  notifyError: notices.notifyError,
}));
const nav = vi.hoisted(() => ({ goto: vi.fn() }));
vi.mock('$app/navigation', async (importOriginal) => ({
  ...(await importOriginal<typeof import('$app/navigation')>()),
  goto: nav.goto,
}));
await fillApiDouble(api);

import Page from './+page.svelte';
import { page } from '../../../../vitest-stubs/app-state.svelte';
import Harness from '$lib/currentUserHarness.test.svelte';

const user = {
  username: 'alice',
  display_name: 'Alice',
  bot_name: 'Istota',
  is_admin: false,
  features: { briefings: true, admin: false },
} as User;

const at = (query: string) =>
  (page.url = new URL(`http://localhost/briefings/settings/${query ? `?${query}` : ''}`));

/** The server's side: what a save adds is in the next listing. */
let lastId = 0;
let rows: UserBriefingRow[];
let outputs: string[];

function row(name: string, over: Partial<UserBriefingRow> = {}): UserBriefingRow {
  return {
    id: ++lastId,
    name,
    cron: '0 7 * * *',
    title: '',
    output: 'web',
    conversation_token: '',
    enabled: true,
    ...over,
  } as UserBriefingRow;
}

beforeEach(() => {
  vi.clearAllMocks();
  rows = [];
  outputs = ['web'];
  nav.goto.mockImplementation(async (url: string) => {
    page.url = new URL(url, 'http://localhost/');
  });
  api.getBriefings.mockImplementation(async () => ({
    briefings: structuredClone(rows),
    outputs,
    rooms: [],
  }));
  api.getBriefingConfig.mockImplementation(async () => ({
    briefings: [],
    schedule_names: rows.map((r) => r.name),
    source_kinds: [],
    structured_kinds: [],
    block_templates: [],
  }));
  api.upsertBriefing.mockImplementation(async (saved: Partial<UserBriefingRow>) => {
    rows.push(row(saved.name!, saved));
    return {};
  });
  api.deleteBriefing.mockImplementation(async (id: number) => {
    rows = rows.filter((r) => r.id !== id);
  });
  api.getBriefingTargets.mockResolvedValue({
    targets: [],
    channels: ['in_app'],
    timezone: 'UTC',
    source_scopes: {},
  });
  api.getBrowsePresets.mockResolvedValue({ presets: [] });
  api.getFeedOptions.mockResolvedValue({ available: false, subscriptions: [], categories: [] });
  api.getSharedBlockOptions.mockResolvedValue({ options: [] });
  api.getEmailAccounts.mockResolvedValue({ accounts: [] });
  api.getProfile.mockResolvedValue({ profile: { briefing_email_html: true, managed: [] } });
  api.getBriefingArchive.mockResolvedValue({ items: [], total: 0, briefing_names: [] });
});
afterEach(cleanup);

const show = () => render(Harness, { component: Page, user });

async function create(title: string) {
  await fireEvent.input(await screen.findByPlaceholderText('Morning news'), {
    target: { value: title },
  });
  await fireEvent.click(screen.getByRole('button', { name: 'Create briefing' }));
}
const delivery = () => screen.findByRole('button', { name: selectName('Delivery') });
/** The editor's own title field, which says whose editor it is. */
const titleField = (name: string) => screen.findByDisplayValue(name);

describe('creating a briefing', () => {
  it('opens the first briefing a user makes', async () => {
    at('new=1');
    show();
    await create('Good morning');

    await screen.findByRole('heading', { name: 'Schedule and delivery' });
    await titleField('Good morning');
    expect(page.url.searchParams.get('name')).toBe('good-morning');
    expect(screen.queryByText('No briefings yet')).toBeNull();
    expect(notices.notifyError).not.toHaveBeenCalled();
  });

  it('opens the second one, not the one that was there', async () => {
    rows = [row('evening', { title: 'Evening digest' })];
    at('new=1');
    show();
    await create('Good morning');

    await titleField('Good morning');
    expect(screen.queryByDisplayValue('Evening digest')).toBeNull();
  });

  it('says the reload failed, not the save, and Retry opens the briefing', async () => {
    at('new=1');
    show();
    await screen.findByPlaceholderText('Morning news');
    api.getBriefings.mockRejectedValueOnce(new Error('Schedules unavailable'));
    await create('Good morning');

    await screen.findByText(/Schedules unavailable/);
    expect(notices.notifyError).not.toHaveBeenCalled();
    expect(page.url.searchParams.get('name')).toBe('good-morning');
    expect(screen.queryByText(/No briefing/)).toBeNull();

    await fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await titleField('Good morning');
    expect(api.upsertBriefing).toHaveBeenCalledTimes(1);
  });

  it('starts at Web where nothing else is set up, and saves that', async () => {
    at('new=1');
    show();
    await screen.findByPlaceholderText('Morning news');
    expect((await delivery()).textContent).toContain('Web');
    await create('Good morning');
    await waitFor(() =>
      expect(api.upsertBriefing).toHaveBeenCalledWith(expect.objectContaining({ output: 'web' })),
    );
  });

  it('starts at Web whatever else is offered', async () => {
    outputs = ['email', 'ntfy', 'talk', 'web'];
    at('new=1');
    show();
    expect((await delivery()).textContent).toContain('Web');
  });
});

describe('a name the list does not have', () => {
  it('says so and opens no other briefing', async () => {
    rows = [row('evening', { title: 'Evening digest' })];
    at('name=gone');
    show();

    await screen.findByText('Briefing not found');
    expect(screen.getByText(/gone/)).toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: 'Schedule and delivery' })).toBeNull();
    expect(screen.queryByLabelText('Briefing actions')).toBeNull();

    // Another address, by the list or by Back, opens its own briefing.
    at('name=evening');
    await titleField('Evening digest');
    at('name=gone');
    await screen.findByText('Briefing not found');
  });

  it('says so with no briefings at all', async () => {
    at('name=gone');
    show();
    await screen.findByText('Briefing not found');
  });

  it('leaves the bare address on the first briefing', async () => {
    rows = [row('evening', { title: 'Evening digest' })];
    at('');
    show();
    await titleField('Evening digest');
  });
});

describe('duplicate and delete', () => {
  async function act(item: string) {
    await fireEvent.keyDown(await screen.findByLabelText('Briefing actions'), { key: 'Enter' });
    await fireEvent.click(await screen.findByRole('menuitem', { name: item }));
  }

  it('opens the copy when the reload after it fails, and does not call it a failed copy', async () => {
    rows = [row('evening', { title: 'Evening digest' })];
    at('name=evening');
    show();
    await titleField('Evening digest');
    api.getBriefingConfig.mockRejectedValueOnce(new Error('Content unavailable'));
    await act('Duplicate');

    await screen.findByText(/Content unavailable/);
    expect(notices.notifyError).not.toHaveBeenCalled();
    await fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await titleField('Evening digest (copy)');
  });

  it('gives a second try a new name after a copy that stopped half way', async () => {
    rows = [row('evening', { title: 'Evening digest' })];
    api.getBriefingConfig.mockImplementation(async () => ({
      briefings: [
        {
          name: 'evening',
          blocks: [
            {
              id: 1,
              briefing_name: 'evening',
              position: 0,
              title: 'News',
              directive: '',
              render_mode: 'synthesis',
              options: {},
              sources: [],
            },
          ],
        },
      ],
      schedule_names: rows.map((r) => r.name),
      source_kinds: [],
      structured_kinds: [],
      block_templates: [],
    }));
    api.putBriefingBlock.mockRejectedValueOnce(new Error('Block refused'));
    api.putBriefingBlock.mockResolvedValue({ status: 'ok' });
    at('name=evening');
    show();
    await titleField('Evening digest');
    await act('Duplicate');
    await waitFor(() => expect(notices.notifyError).toHaveBeenCalledWith('Block refused'));
    await act('Duplicate');
    await waitFor(() => expect(api.upsertBriefing).toHaveBeenCalledTimes(2));
    expect(api.upsertBriefing.mock.calls.map(([saved]) => saved.name)).toEqual([
      'evening-copy',
      'evening-copy-2',
    ]);
  });

  it('does not call a delete failed when only the reload after it did', async () => {
    rows = [row('evening', { title: 'Evening digest' }), row('weekly', { title: 'Weekly' })];
    at('name=evening');
    show();
    await titleField('Evening digest');
    await act('Delete');
    api.getBriefings.mockRejectedValueOnce(new Error('Schedules unavailable'));
    await fireEvent.click(await screen.findByRole('button', { name: 'Delete' }));

    await screen.findByText(/Schedules unavailable/);
    expect(notices.notifyError).not.toHaveBeenCalled();
    await fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await titleField('Weekly');
  });
});

describe('a briefing with blocks and no schedule', () => {
  it('can be deleted from the page', async () => {
    let left = true;
    api.getBriefingConfig.mockImplementation(async () => ({
      briefings: left ? [{ name: 'old-news', blocks: [] }] : [],
      schedule_names: [],
      source_kinds: [],
      structured_kinds: [],
      block_templates: [],
    }));
    api.deleteUnscheduledBriefing.mockImplementation(async () => {
      left = false;
    });
    at('name=old-news');
    show();
    await fireEvent.keyDown(await screen.findByLabelText('Briefing actions'), { key: 'Enter' });
    expect(screen.queryByRole('menuitem', { name: 'Duplicate' })).toBeNull();
    await fireEvent.click(await screen.findByRole('menuitem', { name: 'Delete' }));
    await screen.findByText(/It has no schedule/);
    await fireEvent.click(await screen.findByRole('button', { name: 'Delete' }));

    await screen.findByText('No briefings yet');
    expect(api.deleteUnscheduledBriefing).toHaveBeenCalledWith('old-news');
    expect(api.deleteBriefing).not.toHaveBeenCalled();
  });
});

describe('a stored output that is no longer offered', () => {
  it.each([
    ['ntfy', '', 'ntfy'],
    ['talk,email', 'tok-1', 'talk'],
  ])('shows and saves %s as it is', async (output, token, shown) => {
    rows = [row('pushed', { title: 'Pushed', output, conversation_token: token })];
    at('name=pushed');
    show();
    const field = await titleField('Pushed');
    expect((await delivery()).textContent?.toLowerCase()).toContain(shown);

    await fireEvent.input(field, { target: { value: 'Pushed daily' } });
    await waitFor(() => expect(get(headerSave)?.dirty).toBe(true));
    await get(headerSave)!.save();
    expect(api.upsertBriefing).toHaveBeenCalledWith(
      expect.objectContaining({ title: 'Pushed daily', output, conversation_token: token }),
    );
  });
});
