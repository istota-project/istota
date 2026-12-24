/**
 * A provider's WireGuard file, read in the browser. The text holds a private
 * key, so it is never sent or stored: only the fields this returns are, and no
 * message repeats anything from the file.
 */
export interface WireGuardFile {
  privateKey: string;
  /** The interface's IPv4 address, as written, prefix included. */
  address: string;
  /** Empty when the file has none, which most do not. */
  presharedKey: string;
  /** The server, for a provider that is not a named one. */
  publicKey: string;
  endpoint: string;
}

export type WireGuardResult = { ok: true; file: WireGuardFile } | { ok: false; message: string };

/** A WireGuard file is under a kilobyte. */
export const MAX_FILE_BYTES = 64 * 1024;

const ZIP =
  'That is a zip with many files in it. Unpack it, then choose one of the files that end in .conf.';
const TOO_LARGE = 'That file is too large to be a WireGuard file. Those end in .conf.';
const NOT_WIREGUARD =
  'That is not a WireGuard file. Download the WireGuard configuration from your provider; its name ends in .conf.';
const NO_KEY =
  'There is no complete private key in it. Download the file again, or fill in the fields below.';
const NO_ADDRESS =
  'There is no IPv4 address in it, and the VPN needs one. Download the file again with IPv4 included, or fill in the fields below.';
const UNREADABLE = 'The file could not be read. Try again, or paste its text instead.';

const KEY = /^[A-Za-z0-9+/]{43}=$/;
const IPV4 = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})(\/\d{1,2})?$/;

const refuse = (message: string): WireGuardResult => ({ ok: false, message });

function isIpv4(value: string): boolean {
  const match = IPV4.exec(value);
  return !!match && match.slice(1, 5).every((part) => Number(part) <= 255);
}

export function parseWireGuard(text: string): WireGuardResult {
  if (text.startsWith('PK\u0003\u0004')) return refuse(ZIP);
  if (text.length > MAX_FILE_BYTES) return refuse(TOO_LARGE);

  const iface: Record<string, string> = {};
  const peer: Record<string, string> = {};
  const addresses: string[] = [];
  let section = '';
  let peers = 0;

  for (const raw of text.replace(/^\uFEFF/, '').split(/\r\n|\r|\n/)) {
    const line = raw.replace(/[#;].*$/, '').trim();
    if (!line) continue;
    const header = /^\[\s*(\w+)\s*\]$/.exec(line);
    if (header) {
      section = header[1].toLowerCase();
      if (section === 'peer') peers += 1;
      continue;
    }
    // Only the first `=`: a key ends in one of its own.
    const at = line.indexOf('=');
    if (at < 0) continue;
    const name = line.slice(0, at).trim().toLowerCase();
    const value = line.slice(at + 1).trim();
    if (section === 'interface') {
      if (name === 'address') addresses.push(...value.split(',').map((part) => part.trim()));
      else iface[name] ??= value;
    } else if (section === 'peer' && peers === 1) {
      peer[name] ??= value;
    }
  }

  if (!('privatekey' in iface) && !addresses.length && !peers) return refuse(NOT_WIREGUARD);
  if (!KEY.test(iface.privatekey ?? '')) return refuse(NO_KEY);
  const address = addresses.find(isIpv4);
  if (!address) return refuse(NO_ADDRESS);

  return {
    ok: true,
    file: {
      privateKey: iface.privatekey,
      address,
      presharedKey: peer.presharedkey ?? '',
      publicKey: peer.publickey ?? '',
      endpoint: peer.endpoint ?? '',
    },
  };
}

export async function readWireGuardFile(file: File): Promise<WireGuardResult> {
  try {
    // By name before size: a provider's zip can be larger than the cap.
    if (/\.zip$/i.test(file.name)) return refuse(ZIP);
    if ((await file.slice(0, 4).text()) === 'PK\u0003\u0004') return refuse(ZIP);
    if (file.size > MAX_FILE_BYTES) return refuse(TOO_LARGE);
    return parseWireGuard(await file.text());
  } catch {
    return refuse(UNREADABLE);
  }
}
