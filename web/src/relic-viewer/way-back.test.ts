import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { wayBack } from './way-back';

const RELICS = '/istota/files?view=relics';
const CHAT = '/istota/chat/?room=web-ann-general';

function cameFrom(address: string) {
  vi.spyOn(document, 'referrer', 'get').mockReturnValue(
    address.startsWith('/') ? location.origin + address : address,
  );
}

function runIn(where: 'app' | 'home screen' | 'browser') {
  const agent = where === 'app' ? 'Mozilla/5.0 (iPhone) IstotaApp/0.19.0' : 'Mozilla/5.0 (iPhone)';
  vi.spyOn(navigator, 'userAgent', 'get').mockReturnValue(agent);
  vi.stubGlobal('matchMedia', (query: string) => ({
    matches: where === 'home screen' && query === '(display-mode: standalone)',
  }));
}

beforeEach(() => history.replaceState(null, '', '/istota/relics/0123456789abcdef/'));

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('the way back', () => {
  it('goes to the page the relic was opened from', () => {
    cameFrom(CHAT);
    runIn('app');
    expect(wayBack()).toBe(CHAT);
    history.replaceState(null, '');
    runIn('home screen');
    expect(wayBack()).toBe(CHAT);
  });

  it('is kept over a reload, after which WebKit has no referrer', () => {
    runIn('home screen');
    cameFrom(CHAT);
    wayBack();
    cameFrom('');
    expect(wayBack()).toBe(CHAT);
  });

  it.each([
    '',
    'https://example.com/istota/chat/',
    '/istota/login?next=relic-0123456789abcdef',
    '/istota/secret?token=x',
    '/istota/relics/fedcba9876543210/',
    '/r/some-token',
  ])('is the list of relics in the app, opened from %j', (address) => {
    runIn('app');
    cameFrom(address);
    expect(wayBack()).toBe(RELICS);
  });

  it('is not there on a relic’s own icon, or in a browser', () => {
    runIn('home screen');
    cameFrom('');
    expect(wayBack()).toBeNull();
    runIn('browser');
    cameFrom(CHAT);
    expect(wayBack()).toBeNull();
  });
});
