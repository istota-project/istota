import type { AdminVpnConnection } from '$lib/api';

/** The `[vpn]` providers by name, and where a set of answers leaves from: the
 *  setup page and Admin > Connections. The ids are `VPN_PROVIDERS` in
 *  `config.py`, held equal by `setupDraft.test.ts`. */
export const VPN_PROVIDERS: Record<string, string> = {
  airvpn: 'AirVPN',
  fastestvpn: 'FastestVPN',
  ivpn: 'IVPN',
  mullvad: 'Mullvad',
  nordvpn: 'NordVPN',
  protonvpn: 'Proton VPN',
  surfshark: 'Surfshark',
  windscribe: 'Windscribe',
  custom: 'Another WireGuard server',
};

/** What can use the VPN, by its name in `[vpn] uses`. The ids are `VPN_PARTS` in
 *  `config.py`, held equal by `setupDraft.test.ts`. */
export const VPN_PARTS: Record<string, { label: string; description: string }> = {
  browser: { label: 'Browser', description: 'Pages and PDFs opened in the browser.' },
  web_fetch: { label: 'Page fetches', description: 'Pages read without the browser.' },
  feeds: { label: 'Feeds', description: 'RSS and Atom feeds, Tumblr and Are.na.' },
};

/** What reads do while the VPN stays down, by its value in `[vpn] when_down`. The
 *  ids are `VPN_WHEN_DOWN` in `config.py`, held equal by `setupDraft.test.ts`. */
export const VPN_WHEN_DOWN: Record<string, string> = {
  direct: 'Read websites directly (fail open)',
  block: 'Block those reads (fail closed)',
};

/** The parts in one line. Empty when nothing uses the VPN. */
export function vpnParts(uses: string[]): string {
  return uses.map((part) => VPN_PARTS[part]?.label ?? part).join(', ');
}

export interface VpnExit {
  provider: string;
  endpoint: string;
  relays: string[];
  cities: string[];
  countries: string[];
}

/** The websites that use the VPN, in one line. Empty when none do. */
export function vpnWebsites(allSites: boolean, hosts: string[], direct: string[]): string {
  const through = allSites ? 'All' : hosts.join(', ');
  return through && direct.length ? `${through}, except ${direct.join(', ')}` : through;
}

/** `relays` wins over the wider settings, and another server is its own exit. */
export function vpnExit(vpn: VpnExit): string {
  if (vpn.provider === 'custom') return vpn.endpoint || 'Not set';
  if (vpn.relays.length > 0) return vpn.relays.join(' or ');
  const places = [vpn.cities, vpn.countries].filter((names) => names.length > 0);
  return places.map((names) => names.join(' or ')).join(', ') || 'Any country';
}

/** The VPN's own exit, as `host_exits` names it: `DEFAULT_EXIT` in `vpn_route.py`. */
const DEFAULT_EXIT = 'default';

export interface VpnWay {
  /** The exit's name in the settings. Empty for the websites that name none that can be used. */
  name: string;
  kind: 'default' | 'named' | 'unknown' | 'direct';
  /** Where it leaves from: a place, or the first of its relays. */
  place: string;
  hosts: string[];
  /** Why an exit has no relay. */
  problem: string;
}

type VpnReads = Pick<
  AdminVpnConnection,
  'all_sites' | 'hosts' | 'direct_hosts' | 'exits' | 'host_exits'
> &
  VpnExit;

/** The first relay of a list and how many more there are: a list can be long. */
function relayList(relays: string[]): string {
  const [first = '', ...others] = relays;
  return others.length > 0 ? `${first} and ${others.length} more` : first;
}

/** Each way a website can be read, with the websites that take it: the VPN's own exit
 *  if one does, the named exits, the names that are no exit, then the websites read
 *  without the VPN. */
export function vpnWays(vpn: VpnReads): VpnWay[] {
  const assigned = new Set(Object.values(vpn.host_exits));
  const hosts = (name: string) =>
    Object.keys(vpn.host_exits).filter((host) => vpn.host_exits[host] === name);

  const ways: VpnWay[] = [];
  if (assigned.delete(DEFAULT_EXIT) || vpn.all_sites || vpn.hosts.length > 0) {
    ways.push({
      name: DEFAULT_EXIT,
      kind: 'default',
      place: (vpn.provider !== 'custom' && relayList(vpn.relays)) || vpnExit(vpn),
      hosts: [...new Set([...(vpn.all_sites ? [] : vpn.hosts), ...hosts(DEFAULT_EXIT)])],
      problem: '',
    });
  }
  for (const [name, exit] of Object.entries(vpn.exits)) {
    assigned.delete(name);
    ways.push({
      name,
      kind: 'named',
      place: exit.place || relayList(exit.relays),
      hosts: hosts(name),
      problem: exit.problem,
    });
  }
  for (const name of assigned) {
    ways.push({ name, kind: 'unknown', place: '', hosts: hosts(name), problem: '' });
  }
  if (vpn.direct_hosts.length > 0 && (vpn.all_sites || ways.some((way) => way.hosts.length > 0))) {
    ways.push({
      name: 'no VPN',
      kind: 'direct',
      place: "This server's address",
      hosts: vpn.direct_hosts,
      problem: '',
    });
  }
  return ways;
}
