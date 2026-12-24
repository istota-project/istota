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
