/** Settings > Email's Aliases card: the list, a new address, the mail, and `?alias=`. */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { __history } from '../../../../vitest-stubs/app-navigation';
import { page } from '../../../../vitest-stubs/app-state.svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import type { AliasMessage, MailAlias, User } from '$lib/api';

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
vi.mock('$app/paths', () => ({ base: '/istota' }));
const notices = vi.hoisted(() => ({ notifyError: vi.fn(), notifyWarning: vi.fn() }));
vi.mock('@minot/ui/stores/notices', async (importOriginal) => ({
  ...(await importOriginal<object>()),
  ...notices,
}));
const clipboard = vi.hoisted(() => ({ copyText: vi.fn() }));
vi.mock('@minot/ui/clipboard', () => clipboard);
await fillApiDouble(api);
import { AuthError } from '$lib/api';
import AliasesCard from '$lib/components/settings/AliasesCard.svelte';
import Harness from '$lib/currentUserHarness.test.svelte';

const PAGE = '/istota/settings/email';
const currentUrl = () => __history.entries[__history.index].url;

function alias(overrides: Partial<MailAlias> = {}): MailAlias {
  return {
    id: 7,
    alias: 'k7mfq2xv9tza@bot.example.com',
    label: 'Corner shop',
    service: 'corner-shop',
    purpose: 'notify',
    status: 'live',
    created_at: '2026-12-01 09:00:00',
    last_received_at: '2026-12-20 09:00:00',
    received_count: 2,
    sender_domains: ['shop.example.com'],
    sender_domain_count: 1,
    credential: null,
    ...overrides,
  };
}

function message(overrides: Partial<AliasMessage> = {}): AliasMessage {
  return {
    id: 31,
    received_at: '2026-12-20 09:00:00',
    sender: 'orders@shop.example.com',
    subject: 'Your order',
    body: 'Thanks for the order.',
    body_expired: false,
    ...overrides,
  };
}

function mail(messages: AliasMessage[], extra = {}) {
  return { messages, sign_in_mail_withheld: 0, before: null, ...extra };
}

function refused(error: string, detail: string, extra: object = {}) {
  return Object.assign(new Error(detail), { status: 409, body: { error }, ...extra });
}

function start(url: string) {
  __history.reset(url);
  page.url = new URL(url, 'http://localhost');
  page.state = {};
}

type SendAs = 'off' | 'header' | 'full';
const expireSession = vi.fn();
function mount(aliases: MailAlias[] | Error = [alias()], sendAs: SendAs = 'off') {
  if (aliases instanceof Error) api.getMailAliases.mockRejectedValue(aliases);
  else api.getMailAliases.mockResolvedValue({ aliases, send_as: sendAs });
  return render(Harness, {
    component: AliasesCard,
    user: { username: 'alice', features: {} } as unknown as User,
    onExpireSession: expireSession,
  });
}

async function openMenu(name = 'Corner shop') {
  await fireEvent.click(await screen.findByRole('button', { name: `Actions for ${name}` }));
  return (await screen.findAllByRole('menuitem')).map((item) => item.textContent?.trim());
}
async function choose(item: string, name = 'Corner shop') {
  await openMenu(name);
  await fireEvent.click(screen.getByRole('menuitem', { name: item }));
}

beforeEach(() => {
  start(PAGE);
  api.getAliasMessages.mockResolvedValue(mail([message()]));
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('the card', () => {
  it('is not there with catch-all mode off, whatever the address says', async () => {
    start(`${PAGE}?alias=7`);
    mount(refused('catchall_off', 'catch-all mode is off'));
    await waitFor(() => expect(api.getMailAliases).toHaveBeenCalled());
    expect(screen.queryByRole('heading', { name: 'Aliases' })).toBeNull();
    expect(notices.notifyWarning).not.toHaveBeenCalled();
  });

  it('says what an alias is for while there is none', async () => {
    mount([]);
    expect(
      await screen.findByText(/Make one to give out in place of your own address/),
    ).toBeTruthy();
    expect(screen.queryByText(/Turned off/)).toBeNull();
  });

  it('shows a failed first load with a retry', async () => {
    mount(new Error('Something went wrong. Try again.'));
    expect(await screen.findByRole('alert')).toHaveTextContent('Could not load your aliases.');
    api.getMailAliases.mockResolvedValue({ aliases: [alias()], send_as: 'off' });
    await fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(await screen.findByText('Corner shop')).toBeInTheDocument();
  });

  it.each<[SendAs, boolean]>([
    ['off', false],
    ['header', true],
    ['full', false],
  ])('says what sending as an alias still shows with send_as %s', async (level, said) => {
    mount([alias()], level);
    await screen.findByText('Corner shop');
    expect(screen.queryByText(/still shows Istota's own address/) !== null).toBe(said);
  });

  it('ends the session on a 401', async () => {
    mount(new AuthError());
    await waitFor(() => expect(expireSession).toHaveBeenCalled());
  });

  it('lists the name, the address to copy, and when mail last came', async () => {
    mount([
      alias(),
      alias({ id: 8, label: null, alias: 'new@bot.example.com', last_received_at: null }),
    ]);
    const row = (await screen.findByText('Corner shop')).closest('tr')!;
    expect(within(row).getByText('k7mfq2xv9tza@bot.example.com')).toBeInTheDocument();
    expect(row.querySelector('time')).not.toBeNull();
    await fireEvent.click(screen.getByRole('button', { name: 'Copy the address for Corner shop' }));
    expect(clipboard.copyText.mock.lastCall?.[0]).toBe('k7mfq2xv9tza@bot.example.com');
    expect(screen.queryByRole('dialog')).toBeNull();
    // No label: the service stands in for it.
    expect(screen.getByText('corner-shop').closest('tr')).toHaveTextContent('No mail');
  });

  it('marks an alias whose mail is not kept, and one that belongs to a credential', async () => {
    mount([
      alias({ purpose: 'discard' }),
      alias({ id: 8, label: 'Tickets', purpose: 'signup', credential: 'generated_tickets' }),
    ]);
    const row = async (name: string) => (await screen.findByText(name)).closest('tr');
    expect(await row('Corner shop')).toHaveTextContent('Not kept');
    expect(await row('Tickets')).toHaveTextContent('Credential');
    expect(await openMenu('Tickets')).toEqual(['Messages']);
  });

  it('opens the mail from the row', async () => {
    mount();
    await fireEvent.click(await screen.findByText('Corner shop'));
    expect(await screen.findByRole('dialog', { name: 'Corner shop' })).toBeInTheDocument();
  });
});

describe('turning one off and on', () => {
  it('moves it below, and back', async () => {
    mount();
    api.setMailAliasOn.mockResolvedValueOnce({ alias: alias({ status: 'revoked' }) });
    await choose('Turn off');
    expect(api.setMailAliasOn).toHaveBeenCalledWith(7, false);
    expect(await screen.findByText('Turned off (1)')).toBeInTheDocument();
    expect(screen.getByText('All your aliases are turned off.')).toBeInTheDocument();
    api.setMailAliasOn.mockResolvedValueOnce({ alias: alias() });
    await choose('Turn on');
    expect(api.setMailAliasOn).toHaveBeenLastCalledWith(7, true);
    await waitFor(() => expect(screen.queryByText('Turned off (1)')).toBeNull());
  });

  it('says why it was refused', async () => {
    mount([alias({ status: 'revoked' })]);
    api.setMailAliasOn.mockRejectedValue(refused('limit', 'You have as many as allowed.'));
    await choose('Turn on');
    await waitFor(() =>
      expect(notices.notifyError).toHaveBeenCalledWith('You have as many as allowed.'),
    );
    expect(screen.getByText('Turned off (1)')).toBeInTheDocument();
  });
});

describe('a new alias', () => {
  async function form() {
    mount([]);
    await fireEvent.click(await screen.findByRole('button', { name: '+ New alias' }));
    return within(await screen.findByRole('dialog', { name: 'New alias' }));
  }

  it('is made from the label and shown with a copy button', async () => {
    const dialog = await form();
    const create = dialog.getByRole('button', { name: 'Create' });
    expect(create).toBeDisabled();
    expect(dialog.getByRole('checkbox', { name: 'Tell me when mail arrives' })).toBeChecked();
    await fireEvent.input(dialog.getByLabelText('What is it for?'), {
      target: { value: ' Corner shop ' },
    });
    api.createMailAlias.mockResolvedValue({ alias: alias({ last_received_at: null }) });
    await fireEvent.click(create);
    const answer = within(await screen.findByRole('dialog', { name: 'Your new alias' }));
    expect(api.createMailAlias).toHaveBeenCalledWith({ label: 'Corner shop', notify: true });
    expect(answer.getByDisplayValue('k7mfq2xv9tza@bot.example.com')).toBeInTheDocument();
    expect(answer.getByRole('button', { name: 'Copy Address' })).toBeInTheDocument();
    await fireEvent.click(answer.getByRole('button', { name: 'Done' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(screen.getByText('Corner shop')).toBeInTheDocument();
  });

  it('keeps no mail when nobody is to be told', async () => {
    const dialog = await form();
    await fireEvent.input(dialog.getByLabelText('What is it for?'), { target: { value: 'Shop' } });
    await fireEvent.click(dialog.getByRole('checkbox'));
    api.createMailAlias.mockResolvedValue({ alias: alias({ purpose: 'discard' }) });
    await fireEvent.click(dialog.getByRole('button', { name: 'Create' }));
    expect(await screen.findByText(/Mail to it is not kept/)).toBeInTheDocument();
    expect(api.createMailAlias).toHaveBeenCalledWith({ label: 'Shop', notify: false });
  });

  it.each([
    ['label', 'Use at most 200 characters.'],
    [null, 'You have as many as allowed.'],
  ])('stays open with the refusal (%s)', async (field, detail) => {
    const dialog = await form();
    await fireEvent.input(dialog.getByLabelText('What is it for?'), { target: { value: 'Shop' } });
    api.createMailAlias.mockRejectedValue(refused('x', detail, { field }));
    await fireEvent.click(dialog.getByRole('button', { name: 'Create' }));
    expect(await dialog.findByText(detail)).toBeInTheDocument();
    expect(dialog.getByLabelText('What is it for?')).toHaveValue('Shop');
  });
});

describe('the messages', () => {
  it('opens from the menu into the address, and closes out of it', async () => {
    mount();
    await choose('Messages');
    const dialog = within(await screen.findByRole('dialog', { name: 'Corner shop' }));
    expect(currentUrl()).toBe(`${PAGE}?alias=7`);
    expect(dialog.getByText('From shop.example.com')).toBeInTheDocument();
    expect(api.getAliasMessages).toHaveBeenCalledWith(7);
    expect(await dialog.findByRole('heading', { name: 'Your order' })).toBeInTheDocument();
    expect(dialog.getByText('orders@shop.example.com')).toBeInTheDocument();
    await fireEvent.click(dialog.getByRole('button', { name: 'Close' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(currentUrl()).toBe(PAGE);
  });

  it('opens from the link of a notice, a turned-off alias too', async () => {
    start(`${PAGE}?alias=7`);
    mount([alias({ status: 'revoked' })]);
    const dialog = within(await screen.findByRole('dialog', { name: 'Corner shop' }));
    expect(await dialog.findByText('Thanks for the order.')).toBeInTheDocument();
  });

  it('names the credential an alias goes off with', async () => {
    start(`${PAGE}?alias=7`);
    mount([alias({ purpose: 'signup', credential: 'generated_corner_shop' })]);
    const dialog = within(await screen.findByRole('dialog', { name: 'Corner shop' }));
    expect(dialog.getByRole('link', { name: 'generated_corner_shop' })).toHaveAttribute(
      'href',
      '/istota/settings/credentials',
    );
  });

  it('leads from an address of the feeds to where it is set up', async () => {
    api.getAliasMessages.mockResolvedValue(mail([]));
    mount([alias({ purpose: 'feed', label: 'Letters' })]);
    expect((await screen.findByText('Letters')).closest('tr')).toHaveTextContent('Feeds');
    await openMenu('Letters');
    const settings = { name: 'Feeds settings' };
    const href = '/istota/feeds/settings';
    expect(screen.getByRole('menuitem', settings)).toHaveAttribute('href', href);
    await fireEvent.click(screen.getByRole('menuitem', { name: 'Messages' }));
    const dialog = within(await screen.findByRole('dialog', { name: 'Letters' }));
    expect(dialog.getByRole('link', settings)).toHaveAttribute('href', href);
    expect(await dialog.findByText('No held mail.')).toBeInTheDocument();
  });

  it('leaves an id that is not among the user’s own, once', async () => {
    start(`${PAGE}?alias=99`);
    mount();
    expect(await screen.findByText('Corner shop')).toBeInTheDocument();
    await waitFor(() => expect(currentUrl()).toBe(PAGE));
    expect(notices.notifyWarning).toHaveBeenCalledOnce();
    expect(api.getAliasMessages).not.toHaveBeenCalled();
    expect(api.getMailAliases).toHaveBeenCalledOnce();
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  async function shown(answer: object) {
    api.getAliasMessages.mockResolvedValue(answer);
    start(`${PAGE}?alias=7`);
    mount();
    return within(await screen.findByRole('dialog', { name: 'Corner shop' }));
  }

  it('draws a body as text, with links that name their host', async () => {
    const dialog = await shown(
      mail([
        message({
          subject: '<img src=x onerror=alert(1)>',
          body: '<b>Hi</b> [Pay](/settings)\nhttps://bank.example.com@evil.example.org/pay javascript:alert(1)',
        }),
      ]),
    );
    expect(await dialog.findByText(/<b>Hi<\/b> \[Pay\]\(\/settings\)/)).toBeInTheDocument();
    expect(dialog.getByText('<img src=x onerror=alert(1)>')).toBeInTheDocument();
    const [link, ...others] = dialog.getAllByRole('link');
    expect(others).toEqual([]);
    expect(link).toHaveTextContent('evil.example.org/pay');
    expect(link).toHaveAttribute('target', '_blank');
    expect(link).toHaveAttribute('rel', 'noopener noreferrer');
  });

  it('says which mail has no text and why', async () => {
    const dialog = await shown(
      mail(
        [
          message({ body: null, body_expired: true }),
          message({ id: 30, subject: null, sender: '', body: '\n' }),
        ],
        { sign_in_mail_withheld: 2 },
      ),
    );
    expect(await dialog.findByText('The text of this message is no longer kept.')).toBeTruthy();
    expect(dialog.getByText('This message has no text.')).toBeInTheDocument();
    expect(dialog.getByRole('heading', { name: 'No subject' })).toBeInTheDocument();
    expect(dialog.getByText('Unknown sender')).toBeInTheDocument();
    expect(dialog.getByText(/2 messages are not shown/)).toBeInTheDocument();
  });

  it('asks for the older mail', async () => {
    const dialog = await shown(mail([message()], { before: 31 }));
    api.getAliasMessages.mockResolvedValue(mail([message({ id: 30, subject: 'Older' })]));
    await fireEvent.click(await dialog.findByRole('button', { name: 'Show older' }));
    expect(await dialog.findByRole('heading', { name: 'Older' })).toBeInTheDocument();
    expect(api.getAliasMessages).toHaveBeenLastCalledWith(7, 31);
    expect(dialog.getByRole('heading', { name: 'Your order' })).toBeInTheDocument();
    expect(dialog.queryByRole('button', { name: 'Show older' })).toBeNull();
  });

  it('says that a load failed, and that there is no mail', async () => {
    api.getAliasMessages.mockRejectedValueOnce(new Error('Cannot be read.'));
    start(`${PAGE}?alias=7`);
    mount();
    const dialog = within(await screen.findByRole('dialog', { name: 'Corner shop' }));
    expect(await dialog.findByRole('alert')).toHaveTextContent('Could not load the messages.');
    api.getAliasMessages.mockResolvedValue(mail([]));
    await fireEvent.click(dialog.getByRole('button', { name: 'Retry' }));
    expect(await dialog.findByText('No mail here yet.')).toBeInTheDocument();
  });
});
