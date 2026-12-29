import { describe, expect, it } from 'vitest';
import type { MailDomainCheck, MailProvider, MailSuggestion } from '$lib/api';
import fixture from './mailProviders.fixture.json';
import {
  domainNote,
  fieldsAfterChoice,
  providerOptions,
  splitSteps,
  suggestionNote,
  UNSET,
} from './mailProviders';

// Held equal to the server's list by `tests/test_mail_providers.py`, whose
// `TestChoosing` has these same cases.
const PROVIDERS = fixture as MailProvider[];
const names = { bot: 'Istota', provider: 'Purelymail' };

describe('fieldsAfterChoice', () => {
  it('fills the servers in', () => {
    expect(fieldsAfterChoice(PROVIDERS, '', 'purelymail', UNSET)).toEqual({
      imap_host: 'imap.purelymail.com',
      imap_port: 993,
      smtp_host: 'smtp.purelymail.com',
      smtp_port: 465,
      authserv_id: '',
    });
    expect(fieldsAfterChoice(PROVIDERS, '', 'google_workspace', UNSET).authserv_id).toBe(
      'mx.google.com',
    );
  });

  it('empties only what the last provider filled in', () => {
    const google = fieldsAfterChoice(PROVIDERS, '', 'google_workspace', UNSET);
    expect(fieldsAfterChoice(PROVIDERS, 'google_workspace', '', google)).toEqual(UNSET);
    const typed = { ...google, smtp_host: 'smtp.example.net', smtp_port: 2525 };
    expect(fieldsAfterChoice(PROVIDERS, 'google_workspace', 'self_hosted', typed)).toEqual({
      ...UNSET,
      smtp_host: 'smtp.example.net',
      smtp_port: 2525,
    });
  });

  it.each(['', 'self_hosted', 'from_a_later_release'])('leaves typed servers for "%s"', (id) => {
    const typed = {
      imap_host: 'mail.example.net',
      imap_port: 1993,
      smtp_host: 'mail.example.net',
      smtp_port: 587,
      authserv_id: 'mx.example.net',
    };
    expect(fieldsAfterChoice(PROVIDERS, '', id, typed)).toEqual(typed);
  });
});

describe('the list', () => {
  it('keeps a stored id it does not know, and gives Other a value', () => {
    expect(providerOptions(PROVIDERS).at(-1)).toEqual({ value: 'other', label: 'Other' });
    expect(providerOptions(PROVIDERS, 'someone_new').at(-1)).toEqual({
      value: 'someone_new',
      label: 'someone_new',
    });
    expect(providerOptions(PROVIDERS, 'migadu')).toHaveLength(PROVIDERS.length);
  });

  it('sets the catch-all steps apart', () => {
    const { always, catchall } = splitSteps(PROVIDERS.find((p) => p.id === 'migadu')!);
    expect(always.map((s) => s.id)).toEqual(['domain', 'dns', 'mailbox', 'spam']);
    expect(catchall.map((s) => s.id)).toEqual(['catch_all', 'send_as']);
  });
});

describe('what DNS says, in words', () => {
  const suggestion = (over: Partial<MailSuggestion>): MailSuggestion => ({
    state: 'offer',
    address: 'istota@istota.example.com',
    domain: 'istota.example.com',
    reason: 'own_name',
    mx: [],
    ...over,
  });

  it('names the mail domain and the way out where DNS refuses an MX', () => {
    const own = suggestionNote(suggestion({}), names)!;
    expect(own.text).toContain('only if nobody else has mail at istota.example.com');
    expect(own.text).toContain('use mail.istota.example.com.');
    const tunnel = suggestion({ reason: 'tunnel', domain: 'mail.istota.example.com' });
    expect(suggestionNote(tunnel, names)!.text).toContain(
      'istota.example.com goes through a tunnel',
    );
  });

  it('never reads a failed lookup as no MX', () => {
    const failed = suggestionNote(suggestion({ state: 'failed', address: '' }), names)!;
    expect(failed).toMatchObject({ variant: 'warn', retry: true });
    expect(failed.text).toMatch(/^Could not check/);
    expect(suggestionNote(suggestion({ state: 'none' }), names)).toBeNull();
  });

  it.each([
    ['elsewhere', 'warn', "goes to mx.example.net, which is not Purelymail's"],
    ['cname', 'warn', 'is a CNAME'],
    ['none', 'info', 'has no MX record yet'],
    ['no_mail', 'info', 'takes no mail'],
    ['ok', 'success', 'goes to Purelymail'],
    ['mx', 'info', 'Check that this is the server'],
    ['failed', 'warn', 'Could not check'],
  ] as const)('says %s', (state, variant, text) => {
    const check: MailDomainCheck = { state, domain: 'bot.example.com', mx: ['mx.example.net'] };
    const note = domainNote(check, names)!;
    expect(note.variant).toBe(variant);
    expect(note.text).toContain(text);
  });
});
