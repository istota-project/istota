import { describe, expect, it, vi } from 'vitest';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);
import { sameServer, serverName, tokenPageUrl } from './forgeAccounts';

describe('tokenPageUrl', () => {
  it.each([
    [
      'gitlab',
      'https://git.example.com',
      'https://git.example.com/-/user_settings/personal_access_tokens?name=Istota&scopes=api',
    ],
    [
      'gitlab',
      ' https://example.com:8443/gitlab/ ',
      'https://example.com:8443/gitlab/-/user_settings/personal_access_tokens?name=Istota&scopes=api',
    ],
    [
      'github',
      'https://github.com/',
      'https://github.com/settings/tokens/new?description=Istota&scopes=repo',
    ],
    [
      'gitea',
      'https://example.com:3000/git/',
      'https://example.com:3000/git/user/settings/applications',
    ],
  ])('opens the page of the %s server at %s', (forge, address, page) => {
    expect(tokenPageUrl(forge, address)).toBe(page);
  });

  it.each([
    '',
    'https://',
    'git.example.com',
    'http://git.example.com',
    'https://alice:pw@git.example.com',
    'https://git.example.com/?next=x',
    'https://git.example.com/#x',
    'https://git example.com',
    'javascript:alert(1)//https://git.example.com',
  ])('has no page for %j', (address) => {
    expect(tokenPageUrl('gitlab', address)).toBeNull();
  });

  it('has no page for a forge whose token page is not known', () => {
    expect(tokenPageUrl('other', 'https://git.example.com')).toBeNull();
  });
});

it('compares servers and not their spelling', () => {
  expect(sameServer('https://git.example.com', ' HTTPS://Git.Example.com:443/ ')).toBe(true);
  expect(sameServer('https://git.example.com', 'https://git.example.com/gitlab')).toBe(false);
  expect(sameServer('https://git.example.com', 'http://git.example.com')).toBe(false);
  expect(sameServer('https://git.example.com', 'https://git.example.com:8443')).toBe(false);
});

it('names a server without its scheme', () => {
  expect(serverName('https://git.example.com/')).toBe('git.example.com');
  expect(serverName('https://example.com/gitlab')).toBe('example.com/gitlab');
});
