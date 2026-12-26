import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, cleanup, screen, waitFor, fireEvent, within } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';

import type {
  AdminNextcloudCheck,
  AdminVpnConnection,
  AdminVpnExit,
  AdminVpnOutage,
} from '$lib/api';

/**
 * The VPN card on `/admin/connections`: status only.
 *
 * The settings come from the web process's config and the rest from the
 * daemon's last `runtime.vpn` check, so the card may call the VPN working only
 * from that check. The boot run leaves the check out, which makes "not checked
 * yet" the ordinary state after a restart.
 */

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);

const doctorRun = vi.hoisted(() => ({ waitForDoctorRun: vi.fn() }));
vi.mock('$lib/doctorRun', () => doctorRun);
const notices = vi.hoisted(() => ({ notifyError: vi.fn() }));
vi.mock('@minot/ui/stores/notices', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@minot/ui/stores/notices')>()),
  notifyError: notices.notifyError,
}));
vi.mock('$app/paths', () => ({ base: '/istota' }));

import Page from './+page.svelte';

const EXIT = "the VPN's exit is 192.0.2.7 in Warsaw, Poland, through the relay pl-waw-wg-101";

function check(over: Partial<AdminNextcloudCheck> = {}): AdminNextcloudCheck {
  return {
    status: 'ok',
    detail: EXIT,
    remedy: '',
    at: new Date(Date.now() - 12 * 60_000).toISOString(),
    stale: false,
    ...over,
  };
}

function connection(over: Partial<AdminVpnConnection> = {}): AdminVpnConnection {
  return {
    id: 'vpn',
    label: 'VPN',
    enabled: true,
    status: 'configured',
    provider: 'mullvad',
    uses: ['browser', 'web_fetch', 'feeds'],
    all_sites: false,
    hosts: ['example.org', 'example.net'],
    direct_hosts: [],
    when_down: 'direct',
    suspension: null,
    countries: ['Poland'],
    cities: [],
    relays: [],
    owned_only: false,
    exits: {},
    host_exits: {},
    exits_supported: true,
    endpoint: '',
    problem: null,
    missing_keys: [],
    key_set: true,
    preshared_key_set: false,
    check: check(),
    ...over,
  };
}

function outage(over: Partial<AdminVpnOutage> = {}): AdminVpnOutage {
  return {
    phase: 'suspended',
    direct: true,
    since: new Date(Date.now() - 23 * 60_000).toISOString(),
    reason: 'no server connected',
    servers_tried: 7,
    next_retry_at: '2026-12-24T09:10:00Z',
    ...over,
  };
}

function exit(over: Partial<AdminVpnExit> = {}): AdminVpnExit {
  return { place: '', relays: [], problem: '', ...over };
}

/** What the card shows beside the name of a named exit. */
function exitRow(card: ReturnType<typeof within>, name: string): HTMLElement {
  const label = within(card.getByTestId('vpn-exits')).getByText(name, { selector: 'dt' });
  return label.nextElementSibling as HTMLElement;
}

async function mount(over: Partial<AdminVpnConnection> = {}) {
  api.getAdminConnections.mockResolvedValue({ connections: [connection(over)] });
  render(Page);
  return within(await screen.findByTestId('vpn-card'));
}

/** The value beside a label in the card's settings list. */
function setting(card: ReturnType<typeof within>, label: string): string | undefined {
  return card.queryByText(label, { selector: 'dt' })?.nextElementSibling?.textContent?.trim();
}

beforeEach(() => {
  api.getAdminConnections.mockReset();
  doctorRun.waitForDoctorRun.mockReset();
  notices.notifyError.mockReset();
});

afterEach(() => {
  cleanup();
});

describe('the VPN card', () => {
  it('shows the exit, its age and the settings of a working VPN', async () => {
    const card = await mount();
    expect(card.getByText('Working')).toBeTruthy();
    const result = card.getByTestId('vpn-check');
    expect(within(result).getByRole('heading').textContent).toBe('Current exit');
    expect(result).toHaveTextContent(EXIT);
    expect(result).toHaveTextContent('checked 12m ago');
    expect(setting(card, 'Provider')).toBe('Mullvad');
    expect(setting(card, 'Used by')).toBe('Browser, Page fetches, Feeds');
    expect(setting(card, 'Leave from')).toBe('Poland');
    expect(setting(card, 'Private key')).toBe('Set');
    expect(setting(card, 'Preshared key')).toBeUndefined();
    expect(card.getByText('example.org')).toBeTruthy();
    expect(card.getByText('example.net')).toBeTruthy();
    expect(card.getByRole('link', { name: 'Configure' }).getAttribute('href')).toBe(
      '/istota/admin/config?section=vpn',
    );
  });

  it.each([
    [{ cities: ['Warsaw', 'Gdansk'] }, 'Leave from', 'Warsaw or Gdansk, Poland'],
    [{ relays: ['pl-waw-wg-101'] }, 'Leave from', 'pl-waw-wg-101'],
    [{ countries: [] }, 'Leave from', 'Any country'],
    [{ provider: 'custom', endpoint: '192.0.2.10:51820' }, 'Server', '192.0.2.10:51820'],
  ])('says where %j leaves from', async (over, label, value) => {
    expect(setting(await mount(over), label)).toBe(value);
  });

  it('names what reads the listed websites directly', async () => {
    const card = await mount({ uses: ['feeds'] });
    expect(setting(card, 'Used by')).toBe('Feeds');
    expect(card.getByText('Read directly for: Browser, Page fetches.')).toBeTruthy();
    cleanup();
    expect((await mount()).queryByText(/Read directly for/)).toBeNull();
  });

  it('lists no websites when nothing uses the VPN', async () => {
    const card = await mount({ uses: [], direct_hosts: ['shop.example.com'] });
    expect(setting(card, 'Used by')).toBe('Nothing');
    expect(card.getByText(/Nothing uses the VPN/)).toBeTruthy();
    expect(card.queryByText('example.org')).toBeNull();
    expect(card.queryByText('shop.example.com')).toBeNull();
    cleanup();
    const broken = await mount({ uses: [], status: 'incomplete', problem: 'no address' });
    expect(broken.getByTestId('vpn-problem')).not.toHaveTextContent('fail');
  });

  it('says plainly that a restart left it unchecked, and never calls it working', async () => {
    const card = await mount({ check: null });
    expect(card.getByText('Not checked')).toBeTruthy();
    expect(card.queryByText('Working')).toBeNull();
    expect(card.getByTestId('vpn-check')).toHaveTextContent('Not checked since the last restart');
    expect(card.queryByText('Current exit')).toBeNull();
    expect(card.getByRole('button', { name: 'Check now' })).toBeTruthy();
  });

  it('shows a failed check with its remedy', async () => {
    const card = await mount({
      check: check({ status: 'fail', detail: 'the tunnel is down', remedy: 'Look at the VPN.' }),
    });
    expect(card.getByText('Failed')).toBeTruthy();
    expect(card.getByText('Last check')).toBeTruthy();
    expect(card.getByText('the tunnel is down')).toBeTruthy();
    expect(card.getByTestId('vpn-remedy')).toHaveTextContent('Look at the VPN.');
  });

  it('does not call an old passing check working, nor its exit current', async () => {
    const card = await mount({ check: check({ stale: true }) });
    expect(card.queryByText('Working')).toBeNull();
    expect(card.getByText('Not checked recently')).toBeTruthy();
    expect(card.getByText('Last check')).toBeTruthy();
    expect(card.getByTestId('vpn-check')).toHaveTextContent(EXIT);
    expect(card.getByText("the daemon's last report is old")).toBeTruthy();
  });

  it('says what an incomplete setup lacks, over any earlier check', async () => {
    const card = await mount({
      status: 'incomplete',
      provider: 'airvpn',
      problem: '[vpn] address is not set',
      missing_keys: ['private', 'preshared'],
      key_set: false,
    });
    expect(card.getByText('Setup incomplete')).toBeTruthy();
    const problem = card.getByTestId('vpn-problem');
    expect(problem).toHaveTextContent('[vpn] address is not set');
    expect(problem).toHaveTextContent('The private key and the preshared key are not set.');
    expect(setting(card, 'Preshared key')).toBe('Not set');
    expect(card.queryByText(EXIT)).toBeNull();
    expect(card.queryByRole('button', { name: 'Check now' })).toBeNull();
  });

  it('says that nothing uses a VPN with no websites', async () => {
    const card = await mount({ hosts: [] });
    expect(card.getByText('None are listed, so nothing uses the VPN.')).toBeTruthy();
  });

  it('names the exceptions to all websites, and not the ignored list', async () => {
    const card = await mount({ all_sites: true, direct_hosts: ['shop.example.com'] });
    expect(card.getByText('All websites')).toBeTruthy();
    expect(card.getByText('shop.example.com')).toBeTruthy();
    expect(card.queryByText('example.org')).toBeNull();
  });

  it('has no exits section without named exits', async () => {
    expect((await mount()).queryByTestId('vpn-exits')).toBeNull();
  });

  it('shows each named exit with its relays and its websites', async () => {
    const card = await mount({
      exits: {
        warsaw: exit({ relays: ['pl-waw-wg-102', 'pl-waw-wg-101'] }),
        new_york: exit({ relays: ['us-nyc-wg-301'] }),
      },
      host_exits: { pl: 'warsaw', 'news.example.com': 'warsaw', 'shop.example.pl': 'default' },
    });
    const exits = within(card.getByTestId('vpn-exits'));
    const row = (name: string) => exits.getByText(name, { selector: 'dt' }).nextElementSibling;
    expect(row('warsaw')).toHaveTextContent('pl-waw-wg-102, pl-waw-wg-101');
    const chips = (name: string) =>
      [...(row(name)?.querySelectorAll('li') ?? [])].map((chip) => chip.textContent);
    expect(chips('warsaw')).toEqual(['pl', 'news.example.com']);
    expect(row('new_york')).toHaveTextContent('us-nyc-wg-301');
    expect(chips('new_york')).toEqual([]);
    expect(row('default')).toHaveTextContent("The VPN's own exit");
    expect(chips('default')).toEqual(['shop.example.pl']);
    expect(exits.queryByText(/fail/)).toBeNull();
    expect(exits.getByText(/A task can also open a page/)).toBeTruthy();
    expect(card.getByText(/and the websites with an exit of their own/)).toBeTruthy();
  });

  it('says which exits cannot work', async () => {
    const card = await mount({
      exits: { new_york: exit({ problem: 'it names no relay' }) },
      host_exits: { 'example.net': 'warsow', 'example.com': '' },
    });
    const exits = within(card.getByTestId('vpn-exits'));
    const row = (name: string) => exits.getByText(name, { selector: 'dt' }).nextElementSibling;
    expect(row('new_york')).toHaveTextContent('It names no relay. Reads through it fail.');
    expect(row('warsow')).toHaveTextContent('No exit has this name');
    expect(row('warsow')).toHaveTextContent('example.net');
    expect(row('No valid name')).toHaveTextContent('example.com');
  });

  it('says that another provider has no named exits', async () => {
    const card = await mount({
      provider: 'airvpn',
      exits: {
        warsaw: exit({ relays: ['pl-waw-wg-101'] }),
        malmo: exit({ place: 'Malmö, Sweden' }),
      },
      host_exits: { pl: 'warsaw' },
      exits_supported: false,
    });
    const exits = card.getByTestId('vpn-exits');
    expect(exitRow(card, 'malmo').textContent?.trim()).toBe('Malmö, Sweden');
    expect(exits).toHaveTextContent('Named exits work with Mullvad only');
    expect(exits).toHaveTextContent('pl-waw-wg-101');
    expect(exits).not.toHaveTextContent('A task can also');
  });

  it('names the place of an exit first, then its relays, then its websites', async () => {
    const relays = Array.from(
      { length: 10 },
      (_, i) => `se-mma-wg-${String(i + 1).padStart(3, '0')}`,
    );
    const card = await mount({
      exits: {
        malmo: exit({ place: 'Malmö, Sweden', relays }),
        warsaw: exit({ relays: ['pl-waw-wg-101'] }),
      },
      host_exits: { se: 'malmo' },
    });
    const malmo = exitRow(card, 'malmo');
    expect(malmo.textContent?.replace(/\s+/g, ' ').trim()).toBe(
      `Malmö, Sweden ${relays.join(', ')} se`,
    );
    expect(within(malmo).getByText('Malmö, Sweden').closest('.caption')).toBeNull();
    // Apart from each other, so that a narrow row can break between any two.
    for (const relay of relays) {
      expect(
        within(malmo)
          .getByText(new RegExp(`^${relay}`))
          .closest('.caption'),
      ).toBeTruthy();
    }
    expect(
      within(exitRow(card, 'warsaw')).getByText('pl-waw-wg-101').closest('.caption'),
    ).toBeNull();
  });

  it('says why a place has no relay', async () => {
    const card = await mount({
      exits: {
        new_york: exit({
          place: 'New York, USA',
          problem: 'mullvad has no city "New York" in USA. Close to it: New York NY',
        }),
      },
      host_exits: { 'news.example.com': 'new_york' },
    });
    const row = exitRow(card, 'new_york');
    expect(row).toHaveTextContent('New York, USA');
    expect(row).toHaveTextContent(
      'Mullvad has no city "New York" in USA. Close to it: New York NY. Reads through it fail.',
    );
    expect(row).toHaveTextContent('news.example.com');
  });

  it.each([
    [{ owned_only: true }, 'Yes'],
    [{ owned_only: false }, 'No'],
    [{ provider: 'airvpn', exits_supported: false }, undefined],
  ])('says whether only owned servers are used, for %j', async (over, value) => {
    expect(setting(await mount(over), 'Owned servers only')).toBe(value);
  });

  it('counts the websites with an exit of their own as using the VPN', async () => {
    const over = {
      hosts: [],
      direct_hosts: ['shop.example.com'],
      exits: { malmo: exit({ place: 'Malmö, Sweden', relays: ['se-mma-wg-101'] }) },
    };
    const card = await mount({ ...over, host_exits: { 'example.pl': 'malmo' } });
    expect(card.getByText(/Only the ones with an exit of their own/)).toBeTruthy();
    expect(card.getByText('shop.example.com')).toBeTruthy();
    cleanup();
    const asked = await mount(over);
    expect(asked.getByText(/a page that a task opens through a named exit/)).toBeTruthy();
    cleanup();
    const unasked = await mount({ ...over, uses: ['feeds'] });
    expect(unasked.getByText('None are listed, so nothing uses the VPN.')).toBeTruthy();
    expect(unasked.getByTestId('vpn-exits')).not.toHaveTextContent('A task can also');
  });

  it('shows an unknown key as unknown', async () => {
    expect(setting(await mount({ key_set: null }), 'Private key')).toBe('Unknown');
  });

  it.each([
    ['direct', 'Read websites directly (fail open)'],
    ['block', 'Block those reads (fail closed)'],
  ])('says what %s does when the VPN stays down', async (when_down, label) => {
    expect(setting(await mount({ when_down }), 'If it stays down')).toBe(label);
  });

  it('says that a suspended VPN lets its websites be read directly', async () => {
    const card = await mount({ status: 'suspended', suspension: outage() });
    expect(card.getByText('Suspended')).toBeTruthy();
    expect(card.queryByText('Working')).toBeNull();
    const said = card.getByTestId('vpn-outage');
    expect(said).toHaveTextContent('The VPN is suspended: no server connected.');
    expect(said).toHaveTextContent("read directly, from this server's own address");
    expect(said).not.toHaveTextContent('blocked');
    expect(setting(card, 'Servers tried')).toBe('7');
    const next = card.getByText('Next try').nextElementSibling?.querySelector('time');
    expect(next?.getAttribute('datetime')).toBe('2026-12-24T09:10:00Z');
    expect(card.getByText('istota-stack vpn resume')).toBeTruthy();
    // The last exit is from before the outage.
    expect(card.queryByTestId('vpn-check')).toBeNull();
    expect(card.queryByRole('button', { name: 'Check now' })).toBeNull();
    expect(setting(card, 'Provider')).toBe('Mullvad');
  });

  it('says that a suspended VPN blocks its reads when it is set to', async () => {
    const card = await mount({
      status: 'suspended',
      when_down: 'block',
      suspension: outage({ direct: false, servers_tried: 20 }),
    });
    const said = card.getByTestId('vpn-outage');
    expect(said).toHaveTextContent('are blocked until it is back');
    expect(said).not.toHaveTextContent('directly');
    expect(setting(card, 'Servers tried')).toBe('20 or more');
  });

  it('waits for a correction when a setting is the cause', async () => {
    const card = await mount({
      status: 'suspended',
      problem: '[vpn] address is not set',
      suspension: outage({
        reason: '[vpn] address is not set.',
        servers_tried: 0,
        next_retry_at: '',
      }),
    });
    expect(card.getByTestId('vpn-outage')).toHaveTextContent('address is not set. The websites');
    expect(setting(card, 'Next try')).toBe('Once the problem is corrected');
    expect(setting(card, 'Servers tried')).toBe('None');
    expect(card.queryByText('Setup incomplete')).toBeNull();
    expect(card.queryByTestId('vpn-problem')).toBeNull();
  });

  it('shows a reason as text', async () => {
    const reason = '<img src=x> [a](https://example.org)';
    const card = await mount({ status: 'suspended', suspension: outage({ reason }) });
    const said = card.getByTestId('vpn-outage');
    expect(said).toHaveTextContent(reason);
    expect(said.querySelector('img, a')).toBeNull();
  });

  it('says that a VPN that is down is being restarted, over an earlier passing check', async () => {
    const card = await mount({
      suspension: outage({ phase: 'failing', direct: false, servers_tried: 0, next_retry_at: '' }),
    });
    expect(card.getByText('Not connected')).toBeTruthy();
    expect(card.queryByText('Working')).toBeNull();
    const said = card.getByTestId('vpn-outage');
    expect(said).toHaveTextContent('The VPN is down: no server connected. First noticed 23m ago.');
    expect(said).toHaveTextContent('reads of the websites that use it fail');
    expect(card.getByText('Last check')).toBeTruthy();
    expect(card.queryByText('Current exit')).toBeNull();
    expect(card.getByRole('button', { name: 'Check now' })).toBeTruthy();
  });

  it('is an empty state while the VPN is off', async () => {
    const card = await mount({
      enabled: false,
      status: 'disabled',
      check: check({ detail: 'the VPN is off' }),
    });
    expect(card.getByText('Off')).toBeTruthy();
    expect(card.getByText(/read from this server's own address/)).toBeTruthy();
    expect(card.getByRole('link', { name: 'Configure' }).getAttribute('href')).toBe(
      '/istota/admin/config?section=vpn',
    );
    expect(card.queryByText('Working')).toBeNull();
    expect(card.queryByRole('button', { name: 'Check now' })).toBeNull();
  });

  it('reads the connections again once the daemon has answered', async () => {
    const card = await mount({ check: null });
    api.getAdminConnections.mockResolvedValue({ connections: [connection()] });
    doctorRun.waitForDoctorRun.mockResolvedValue({ answered: true, cancelled: false });
    await fireEvent.click(card.getByRole('button', { name: 'Check now' }));
    await waitFor(() => expect(card.getByText('Working')).toBeTruthy());
    expect(doctorRun.waitForDoctorRun.mock.calls[0][0]).toBe(false);
  });

  it('keeps the last result and says so when the daemon does not answer', async () => {
    const card = await mount();
    doctorRun.waitForDoctorRun.mockResolvedValue({ answered: false, cancelled: false });
    await fireEvent.click(card.getByRole('button', { name: 'Check now' }));
    await waitFor(() => expect(card.getByText(/has not answered the request yet/)).toBeTruthy());
    expect(card.getByText(EXIT)).toBeTruthy();
    expect(api.getAdminConnections).toHaveBeenCalledTimes(1);
  });

  it('raises a notice when the check cannot be asked for', async () => {
    const card = await mount();
    doctorRun.waitForDoctorRun.mockRejectedValue(new Error('no database'));
    await fireEvent.click(card.getByRole('button', { name: 'Check now' }));
    await waitFor(() => expect(notices.notifyError).toHaveBeenCalledWith('no database'));
  });
});
