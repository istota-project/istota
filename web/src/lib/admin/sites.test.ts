import { expect, it, vi } from 'vitest';
import type { SiteRule } from '$lib/api';
import { ruleItems, rulesOn, siteOf } from './sites';

const person = (user_id: string) => ({
  user_id,
  display_name: user_id[0].toUpperCase() + user_id.slice(1),
});
const site = (host: string, rule: SiteRule['rule'], over: Partial<SiteRule> = {}): SiteRule => ({
  host,
  rule,
  user: null,
  note: '',
  set_by: null,
  set_at: null,
  blocked_by: null,
  ...over,
});

it.each<[string, string, boolean]>([
  ['img.example.com', 'img.example.com', true],
  ['IMG.Example.com.', 'img.example.com', true],
  ['bücher.example', 'xn--bcher-kva.example', true],
  ['store.example:8443', 'store.example', false],
  ['192.0.2.7', '192.0.2.7', false],
  ['192.0.2.7:8080', '192.0.2.7', false],
  ['2001:db8::1', '2001:db8::1', false],
  ['[2001:db8::1]:8080', '2001:db8::1', false],
  // A name that the server takes as a block only.
  ['my_bucket.example.net', 'my_bucket.example.net', false],
])('reads the site in %s', (destination, host, allowable) => {
  expect(siteOf(destination, ['shell'])).toEqual({ host, allowable });
});

it.each<[string, string[]]>([
  ['*', ['shell']],
  ['eve@desk.example', ['mail']],
  ['eve@desk.example', ['skill']],
  ['desk.example', ['mail', 'share']],
  ['user/anna', ['share']],
  ['public', ['share']],
  ['localhost', ['shell']],
  ['odd\\u{200b}.example', ['shell']],
  ['store.example:99999', ['shell']],
  ['', ['shell']],
])('finds no site in %s', (destination, paths) => {
  expect(siteOf(destination, paths)).toBeNull();
});

const dave = person('dave');
const erin = person('erin');
it.each<[string, string, SiteRule[], [string, string[]][]]>([
  ['an allow', 'a.example', [site('a.example', 'allow')], [['allow', []]]],
  ['an allow of the name above', 'x.a.example', [site('a.example', 'allow')], []],
  ['an allow, on another port', 'a.example:8443', [site('a.example', 'allow')], []],
  ['a block', 'a.example:8443', [site('a.example', 'block')], [['block', []]]],
  ['a block of the name above', 'x.a.example', [site('a.example', 'block')], [['block', []]]],
  ['a block of a name that looks alike', 'nota.example', [site('a.example', 'block')], []],
  [
    'an allow without effect',
    'x.a.example',
    [site('x.a.example', 'allow', { blocked_by: 'a.example' }), site('a.example', 'block')],
    [['block', []]],
  ],
  [
    'rules for some beside one for everyone',
    'a.example',
    [
      site('a.example', 'allow', { user: dave }),
      site('a.example', 'allow'),
      site('a.example', 'block', { user: erin }),
    ],
    [
      ['allow', []],
      ['block', ['Erin']],
    ],
  ],
  [
    'two blocks for one user',
    'x.a.example',
    [
      site('a.example', 'block', { user: erin }),
      site('x.a.example', 'block', { user: erin }),
      site('x.a.example', 'block', { user: dave }),
    ],
    [['block', ['Erin', 'Dave']]],
  ],
])('says what stands over a site: %s', (_, destination, sites, expected) => {
  const found = rulesOn(siteOf(destination, ['shell'])!, sites);
  expect(found.map(({ rule, users }) => [rule, users.map((u) => u.display_name)])).toEqual(
    expected,
  );
});

it.each<[string, string, SiteRule[], string[]]>([
  ['both', 'a.example', [], ['Allow site…', 'Block site…']],
  ['a block alone', 'a.example:8443', [], ['Block site…']],
  ['none twice', 'a.example', [site('a.example', 'allow')], ['Block site…']],
  ['none inside a block', 'x.a.example', [site('a.example', 'block')], ['Allow site…']],
  [
    'both beside a rule for one user',
    'a.example',
    [site('a.example', 'block', { user: erin }), site('a.example', 'allow', { user: dave })],
    ['Allow site…', 'Block site…'],
  ],
])('offers %s', (_, destination, sites, labels) => {
  const open = vi.fn();
  const items = ruleItems(siteOf(destination, ['shell']), sites, open);
  expect(items.map((item) => item.label)).toEqual(labels);
  items.at(-1)!.onSelect!();
  expect(open).toHaveBeenCalledExactlyOnceWith({
    host: destination.replace(':8443', ''),
    rule: labels.at(-1) === 'Allow site…' ? 'allow' : 'block',
    user_id: '',
  });
});

it('offers nothing where there is no site', () => {
  expect(ruleItems(null, [], vi.fn())).toEqual([]);
});
