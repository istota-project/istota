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

/** A line of the card's Websites: where the exit leaves from, its websites, and what
 *  else is said beside them. */
function way(card: ReturnType<typeof within>, name: string) {
  const label = within(card.getByTestId('vpn-websites')).getByText(name, { selector: 'dt' });
  const place = label.nextElementSibling as HTMLElement;
  const reads = place.nextElementSibling as HTMLElement;
  return {
    place: place.textContent?.trim(),
    hosts: [...reads.querySelectorAll('li')].map((chip) => chip.textContent),
    said: [...reads.querySelectorAll(':scope > span')].map((span) => span.textContent?.trim()),
  };
}

function wayNames(card: ReturnType<typeof within>): (string | null)[] {
  const labels = card.getByTestId('vpn-websites').querySelectorAll('dt');
  return [...labels].map((label) => label.textContent);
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
    expect(card.getByText(/^checked/)).toHaveTextContent(/^checked 12m ago$/);
    expect(setting(card, 'Provider')).toBe('Mullvad');
    expect(wayNames(card)).toEqual(['default']);
    expect(way(card, 'default')).toEqual({
      place: 'Poland',
      hosts: ['example.org', 'example.net'],
      said: [],
    });
    expect(card.getByRole('link', { name: 'Configure' }).getAttribute('href')).toBe(
      '/istota/admin/config?section=vpn',
    );
  });

  it('leaves out the settings that are as they should be', async () => {
    const card = await mount();
    for (const label of ['Used by', 'Private key', 'Preshared key']) {
      expect(setting(card, label)).toBeUndefined();
    }
  });

  it.each([
    [{ cities: ['Warsaw', 'Gdansk'] }, 'Warsaw or Gdansk, Poland'],
    [{ relays: ['pl-waw-wg-101'] }, 'pl-waw-wg-101'],
    [{ relays: ['pl-waw-wg-101', 'pl-waw-wg-102', 'pl-waw-wg-103'] }, 'pl-waw-wg-101 and 2 more'],
    [{ countries: [] }, 'Any country'],
    [{ provider: 'custom', endpoint: '192.0.2.10:51820' }, '192.0.2.10:51820'],
  ])('says where %j leaves from', async (over, place) => {
    expect(way(await mount(over), 'default').place).toBe(place);
  });

  it('names what uses the VPN when something does not', async () => {
    const card = await mount({ uses: ['web_fetch', 'feeds'] });
    expect(setting(card, 'Used by')).toBe('Page fetches, Feeds only');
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
    expect(card.getByText(/^checked/)).toHaveTextContent("the daemon's last report is old");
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
    expect(way(card, 'default')).toMatchObject({ hosts: [], said: ['All other websites'] });
    expect(way(card, 'no VPN').hosts).toEqual(['shop.example.com']);
    cleanup();
    expect(way(await mount({ all_sites: true }), 'default').said).toEqual(['All websites']);
  });

  it('gives each exit one line, with its place and its websites', async () => {
    const card = await mount({
      exits: {
        malmo: exit({ place: 'Malmö, Sweden', relays: ['se-mma-wg-001', 'se-mma-wg-002'] }),
        warsaw: exit({ relays: ['pl-waw-wg-102', 'pl-waw-wg-101', 'pl-waw-wg-103'] }),
        new_york: exit({ relays: ['us-nyc-wg-301'] }),
      },
      host_exits: {
        se: 'malmo',
        pl: 'warsaw',
        'news.example.com': 'warsaw',
        'shop.example.pl': 'default',
      },
    });
    expect(wayNames(card)).toEqual(['default', 'malmo', 'warsaw', 'new_york']);
    expect(way(card, 'default').hosts).toEqual(['example.org', 'example.net', 'shop.example.pl']);
    expect(way(card, 'malmo')).toEqual({ place: 'Malmö, Sweden', hosts: ['se'], said: [] });
    expect(way(card, 'warsaw')).toEqual({
      place: 'pl-waw-wg-102 and 2 more',
      hosts: ['pl', 'news.example.com'],
      said: [],
    });
    expect(way(card, 'new_york')).toEqual({
      place: 'us-nyc-wg-301',
      hosts: [],
      said: ['Only when a task names it'],
    });
  });

  it('says which exits cannot work, and why', async () => {
    const card = await mount({
      exits: {
        empty: exit({ problem: 'it names no relay' }),
        new_york: exit({
          place: 'New York, USA',
          problem: 'mullvad has no city "New York" in USA. Close to it: New York NY',
        }),
      },
      host_exits: { 'news.example.com': 'new_york', 'example.net': 'warsow', 'example.com': '' },
    });
    expect(way(card, 'empty').said).toContain('It names no relay.');
    expect(way(card, 'new_york')).toEqual({
      place: 'New York, USA',
      hosts: ['news.example.com'],
      said: ['Mullvad has no city "New York" in USA. Close to it: New York NY.'],
    });
    const unknown = 'No exit has this name, so reads through it fail.';
    expect(way(card, 'warsow')).toMatchObject({ hosts: ['example.net'], said: [unknown] });
    expect(way(card, 'no valid name')).toMatchObject({ hosts: ['example.com'], said: [unknown] });
  });

  it('gives the reason once when the last check has it', async () => {
    const problem = 'mullvad owns none of its relays';
    const over = { exits: { warsaw: exit({ problem }) } };
    const detail = `the VPN exit warsaw has no relay, so what is read through it fails: ${problem}`;
    const card = await mount({ ...over, check: check({ status: 'warn', detail }) });
    expect(way(card, 'warsaw').said).toContain('No server, so reads through it fail.');
    expect(card.getAllByText(/owns none of its relays/)).toHaveLength(1);
    cleanup();
    const unchecked = await mount({ ...over, check: null });
    expect(way(unchecked, 'warsaw').said).toContain('Mullvad owns none of its relays.');
  });

  it('says that another provider has no named exits', async () => {
    const over = {
      exits: { malmo: exit({ place: 'Malmö, Sweden' }) },
      host_exits: { se: 'malmo' },
    };
    const card = await mount({ ...over, provider: 'airvpn', exits_supported: false });
    expect(card.getByText(/Named exits work with Mullvad only/)).toBeTruthy();
    expect(way(card, 'malmo').place).toBe('Malmö, Sweden');
    cleanup();
    expect((await mount(over)).queryByText(/Named exits work with/)).toBeNull();
  });

  it('says beside the provider that only owned servers are used', async () => {
    const card = await mount({ owned_only: true });
    expect(setting(card, 'Provider')).toBe('Mullvad, owned servers only');
  });

  it('counts the websites with an exit of their own as using the VPN', async () => {
    const over = {
      hosts: [],
      direct_hosts: ['shop.example.com'],
      exits: { malmo: exit({ place: 'Malmö, Sweden', relays: ['se-mma-wg-101'] }) },
    };
    const card = await mount({ ...over, host_exits: { 'example.pl': 'malmo' } });
    expect(wayNames(card)).toEqual(['malmo', 'no VPN']);
    expect(card.getByText(/Every other website is read directly/)).toBeTruthy();
    cleanup();
    const asked = await mount(over);
    expect(wayNames(asked)).toEqual(['malmo']);
    expect(asked.getByText(/only a page that a task opens through an exit/)).toBeTruthy();
    cleanup();
    const unasked = await mount({ ...over, uses: ['feeds'] });
    expect(unasked.getByText('None are listed, so nothing uses the VPN.')).toBeTruthy();
    expect(way(unasked, 'malmo').said).toEqual(['No websites']);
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
