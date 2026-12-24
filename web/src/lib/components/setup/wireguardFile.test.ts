import { describe, expect, it } from 'vitest';
import { MAX_FILE_BYTES, parseWireGuard, readWireGuardFile } from './wireguardFile';

// Built here because the secret scan refuses a literal key.
const key = (byte: number) => btoa(String.fromCharCode(byte).repeat(32));
const PRIVATE = key(17);
const PRESHARED = key(34);
const PUBLIC = key(51);

const FILE = [
  '[Interface]',
  '# Device: Quiet Otter',
  `PrivateKey = ${PRIVATE}`,
  'Address = 10.64.0.2/32,2001:db8::2/128',
  'DNS = 10.64.0.1',
  '',
  '[Peer]',
  `PublicKey = ${PUBLIC}`,
  'AllowedIPs = 0.0.0.0/0,::0/0',
  'Endpoint = 192.0.2.10:51820',
].join('\n');

function read(text: string) {
  const result = parseWireGuard(text);
  if (!result.ok) throw new Error(result.message);
  return result.file;
}
function refusal(text: string): string {
  const result = parseWireGuard(text);
  if (result.ok) throw new Error('expected a refusal');
  return result.message;
}

describe('parseWireGuard', () => {
  it('reads the fields setup asks for', () => {
    expect(read(FILE)).toEqual({
      privateKey: PRIVATE,
      address: '10.64.0.2/32',
      presharedKey: '',
      publicKey: PUBLIC,
      endpoint: '192.0.2.10:51820',
    });
  });

  it('reads a preshared key', () => {
    expect(read(`${FILE}\nPresharedKey = ${PRESHARED}`).presharedKey).toBe(PRESHARED);
  });

  it.each([
    ['Windows line ends', FILE.replaceAll('\n', '\r\n')],
    ['a byte order mark', `\uFEFF${FILE}`],
    ['no spaces around =', FILE.replaceAll(' = ', '=')],
    [
      'another case',
      FILE.replace('[Interface]', '[INTERFACE]').replace('PrivateKey', 'privatekey'),
    ],
    ['a comment after a value', FILE.replace(PRIVATE, `${PRIVATE} # mine`)],
    [
      'a commented-out key first',
      FILE.replace('PrivateKey', `; PrivateKey = ${PUBLIC}\nPrivateKey`),
    ],
  ])('reads a file with %s', (_name, text) => {
    expect(read(text)).toMatchObject({ privateKey: PRIVATE, address: '10.64.0.2/32' });
  });

  it('takes the IPv4 address wherever it is among several', () => {
    expect(
      read(FILE.replace('10.64.0.2/32,2001:db8::2/128', '2001:db8::2/128, 10.64.0.2')).address,
    ).toBe('10.64.0.2');
    expect(
      read(FILE.replace('10.64.0.2/32,2001:db8::2/128', '2001:db8::2/128\nAddress = 10.64.0.3/32'))
        .address,
    ).toBe('10.64.0.3/32');
  });

  it('takes the first server of several', () => {
    const second = `\n[Peer]\nPublicKey = ${key(68)}\nPresharedKey = ${PRESHARED}\nEndpoint = 192.0.2.99:1`;
    expect(read(FILE + second)).toMatchObject({
      publicKey: PUBLIC,
      presharedKey: '',
      endpoint: '192.0.2.10:51820',
    });
  });

  it.each([
    ['', /not a WireGuard file/],
    ['client\nremote vpn.example.com 1194', /not a WireGuard file/],
    ['PK\u0003\u0004rest', /Unpack it/],
    ['x'.repeat(MAX_FILE_BYTES + 1), /too large/],
    [FILE.replace(PRIVATE, ''), /no complete private key/],
    [FILE.replace(PRIVATE, PRIVATE.slice(0, 20)), /no complete private key/],
    [FILE.replace('10.64.0.2/32,', ''), /no IPv4 address/],
    [FILE.replace('10.64.0.2/32', '10.64.0.999/32'), /no IPv4 address/],
  ])('refuses what it cannot use, repeating none of it (%#)', (text, message) => {
    const said = refusal(text);
    expect(said).toMatch(message);
    expect(said).not.toContain(PRIVATE.slice(0, 20));
  });
});

describe('readWireGuardFile', () => {
  it('reads a chosen file', async () => {
    const result = await readWireGuardFile(new File([FILE], 'quiet-otter.conf'));
    expect(result).toMatchObject({ ok: true, file: { privateKey: PRIVATE } });
  });

  it('says to unpack a zip, by its name or its first bytes', async () => {
    const zip = 'PK\u0003\u0004' + 'x'.repeat(MAX_FILE_BYTES);
    for (const file of [new File([FILE], 'mullvad.ZIP'), new File([zip], 'mullvad')]) {
      const result = await readWireGuardFile(file);
      expect(result).toMatchObject({ ok: false, message: expect.stringContaining('Unpack it') });
    }
  });

  it('refuses a large file', async () => {
    const result = await readWireGuardFile(new File(['x'.repeat(MAX_FILE_BYTES + 1)], 'a.conf'));
    expect(result).toMatchObject({ ok: false, message: expect.stringContaining('too large') });
  });
});
