import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);
import SourceConfigFields from './SourceConfigFields.svelte';
import { newsletterAddresses } from '$lib/mail/newsletterAddresses';

afterEach(cleanup);

function mountSenders(onChange = vi.fn()) {
  render(SourceConfigFields, {
    kind: 'email',
    config: { mode: 'senders', senders: ['news@example.com', '*@example.org'] },
    onChange,
  });
  return onChange;
}

describe('email sender filters', () => {
  // The caption used to be a <label> around the chip list, so a click on it
  // activated the first labelable descendant: the first chip's remove button.
  it('does not remove a sender when the caption is clicked', async () => {
    const onChange = mountSenders();
    const caption = [...document.querySelectorAll('.field-label')].find((l) =>
      l.textContent?.startsWith('Sender filters'),
    );
    await fireEvent.click(caption!);
    expect(onChange).not.toHaveBeenCalled();
  });

  it('still removes a sender from its own button', async () => {
    const onChange = mountSenders();
    await fireEvent.click(screen.getByRole('button', { name: 'Remove news@example.com' }));
    expect(onChange).toHaveBeenCalledWith({ senders: ['*@example.org'] });
  });

  it('names the add field without the caption', () => {
    mountSenders();
    expect(screen.getByRole('textbox', { name: 'Add a sender pattern' })).toBeTruthy();
  });
});

describe('what an email source reads', () => {
  const contact = {
    email: null,
    talk: false,
    shared_address: 'shared@bot.example.com',
    bot_address: 'istota@bot.example.com',
  };
  const mount = (addresses?: string[]) =>
    render(SourceConfigFields, {
      kind: 'email',
      config: {},
      onChange: vi.fn(),
      newsletterAddresses: addresses,
    });

  it('names both addresses in an admin’s own briefing', () => {
    mount(newsletterAddresses(contact, { own: true }));
    expect(
      screen.getByText('Reads mail sent to shared@bot.example.com and istota@bot.example.com.'),
    ).toBeTruthy();
  });

  it('names the shared address alone where others read the briefing', () => {
    mount(newsletterAddresses(contact, { own: false }));
    expect(screen.getByText('Reads mail sent to shared@bot.example.com.')).toBeTruthy();
  });

  it('says that nothing arrives when there is no address to read', () => {
    mount(newsletterAddresses({ ...contact, shared_address: null }, { own: false }));
    expect(screen.getByText(/finds nothing: there is no shared mail address/)).toBeTruthy();
  });

  it('says nothing on a server that does not name them', () => {
    mount(newsletterAddresses({ email: null, talk: false }, { own: true }));
    expect(screen.queryByText(/Reads mail sent to|finds nothing/)).toBeNull();
  });
});

describe('file path check', () => {
  it('checks once after typing stops and drops an answer for an older path', async () => {
    vi.mocked(api.getBriefingPathSuggestions).mockResolvedValue({ paths: [] });
    let answerOld!: (value: { ok: boolean; resolved?: string }) => void;
    vi.mocked(api.checkBriefingPath)
      .mockReturnValueOnce(new Promise((resolve) => (answerOld = resolve)))
      .mockResolvedValueOnce({ ok: true, resolved: '/files/new.md' });
    const props = { kind: 'todos', config: { path: 'old.md' }, onChange: vi.fn() };
    const { rerender } = render(SourceConfigFields, props);
    await waitFor(() => expect(api.checkBriefingPath).toHaveBeenCalledWith('old.md'));

    await rerender({ ...props, config: { path: 'ne' } });
    await rerender({ ...props, config: { path: 'new.md' } });
    await waitFor(() => expect(screen.getByText('Resolves to /files/new.md')).toBeTruthy());
    expect(api.checkBriefingPath).toHaveBeenCalledTimes(2);

    answerOld({ ok: false });
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(screen.getByText('Resolves to /files/new.md')).toBeTruthy();
  });
});

describe('my email account', () => {
  const accounts = [
    { id: 'bot', label: 'Your bot address', address: null, available: true, reason: '' },
    { id: 'imap:3', label: 'Work', address: 'me@example.com', available: true, reason: '' },
  ] as const;

  function mountAccount(account: string) {
    render(SourceConfigFields, {
      kind: 'my_email',
      config: { account },
      emailAccounts: [...accounts],
      onChange: vi.fn(),
    });
  }

  it('shows a connected account that is gone as unavailable', () => {
    mountAccount('imap:9');
    expect(screen.getByText(/This mail account is no longer connected/)).toBeInTheDocument();
    expect(screen.getByText('Mail account no longer connected')).toBeInTheDocument();
  });

  it('says nothing about an account that is still connected', () => {
    mountAccount('imap:3');
    expect(screen.queryByText(/no longer connected/)).toBeNull();
    expect(screen.getByText('Work (me@example.com)')).toBeInTheDocument();
  });
});

describe('what a blank number means', () => {
  it('says a shared block with no max age has no limit', async () => {
    render(SourceConfigFields, { kind: 'shared_block', config: { name: 'x' }, onChange: vi.fn() });
    await fireEvent.click(screen.getByRole('button', { name: 'About Max age (hours)' }));
    expect(await screen.findByText(/Leave blank for no limit/)).toBeInTheDocument();
    expect(screen.getByRole('spinbutton')).toHaveAttribute('placeholder', 'No limit');
  });
});

describe('calendar', () => {
  it('says which calendars the block reads', () => {
    render(SourceConfigFields, { kind: 'calendar', config: {}, onChange: vi.fn() });
    expect(screen.getByText(/connected calendars and Istota's own/)).toBeInTheDocument();
  });
});

describe('calendar window', () => {
  it('shows the smallest window as the day of the run', () => {
    render(SourceConfigFields, {
      kind: 'personal_calendar',
      userId: 'bob',
      config: { owner_id: 'bob', calendar_url: 'https://calendar.example.com/bob/' },
      onChange: vi.fn(),
    });
    expect(screen.getByLabelText('Days ahead')).toHaveTextContent('The day of the run');
  });
});
