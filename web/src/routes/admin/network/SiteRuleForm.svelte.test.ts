import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);
const identity = vi.hoisted(() => ({ expireSession: vi.fn() }));
vi.mock('$lib/userContext', () => ({ getCurrentUser: () => identity }));
// The real store arms auto-dismiss timers that outlive the test.
const notices = vi.hoisted(() => ({ notifyError: vi.fn(), notifySuccess: vi.fn() }));
vi.mock('@minot/ui/stores/notices', () => notices);
import SiteRuleForm from './SiteRuleForm.svelte';

const users = [
  { user_id: 'dave', display_name: 'Dave' },
  { user_id: 'erin', display_name: 'Erin' },
];
const onchanged = vi.fn();
const open = async (draft: Record<string, unknown> = {}) => {
  render(SiteRuleForm, {
    open: true,
    draft: { host: '', rule: 'allow', user_id: '', ...draft },
    users,
    onchanged,
    oncancel: vi.fn(),
  });
  return screen.findByRole('dialog');
};
const pick = async (option: string) => {
  const trigger = screen.getByRole('button', { name: /^For / });
  await fireEvent.pointerDown(trigger, { pointerType: 'mouse', button: 0 });
  await fireEvent.pointerUp(trigger, { pointerType: 'mouse', button: 0 });
  await fireEvent.click(trigger);
  const choice = await screen.findByRole('option', { name: option });
  await fireEvent.pointerUp(choice, { pointerType: 'mouse', button: 0 });
  await fireEvent.click(choice);
};
const rule = (dialog: HTMLElement, name: 'Allow' | 'Block') =>
  fireEvent.click(within(dialog).getByRole('radio', { name }));
const type = (dialog: HTMLElement, label: string | RegExp, value: string) =>
  fireEvent.input(within(dialog).getByLabelText(label), { target: { value } });
const send = (dialog: HTMLElement, name: 'Allow' | 'Block') =>
  fireEvent.click(within(dialog).getByRole('button', { name }));
const refusal = (status: number, code: string, message: string, field: string | null = null) =>
  new api.GroupApiError(status, code, message, undefined, undefined, field);

afterEach(cleanup);
beforeEach(() => {
  vi.resetAllMocks();
  api.addSiteRule.mockResolvedValue({ ok: true });
});

it('says what each choice does and who reads the note', async () => {
  const dialog = await open();
  const checked = 'Web addresses on it are no longer checked';
  expect(dialog).toHaveTextContent(
    `Programs in everyone's chats and full-access jobs can send anything to this site. ${checked}, except for coded private data.`,
  );
  expect(dialog).toHaveTextContent('Only admins see it.');

  await pick('Dave');
  expect(dialog).toHaveTextContent("Programs in Dave's own chats can send anything to this site.");
  expect(dialog).toHaveTextContent(`${checked} there, except for coded private data.`);
  expect(dialog).toHaveTextContent('Dave sees it.');

  await rule(dialog, 'Block');
  expect(dialog).toHaveTextContent("Dave's tasks are refused this site and its subdomains");
  expect(dialog).not.toHaveTextContent(checked);
  expect(dialog).toHaveTextContent('Dave sees it if this denies a request of theirs.');

  await pick('Everyone');
  expect(dialog).toHaveTextContent(
    'Tasks are refused this site and its subdomains, in programs, WebFetch, the browser and skill commands.',
  );
  expect(dialog).toHaveTextContent('Users see it if this denies a request of theirs.');
});

it('sends what was chosen, says so and has the page read again', async () => {
  const dialog = await open();
  expect(within(dialog).getByRole('button', { name: 'Allow' })).toBeDisabled();
  await type(dialog, 'Site', ' ads.example ');
  await rule(dialog, 'Block');
  await pick('Erin');
  expect(within(dialog).getByLabelText(/^Note/)).toHaveAttribute('maxlength', '300');
  await type(dialog, /^Note/, ' Too many ads ');
  await send(dialog, 'Block');
  await waitFor(() =>
    expect(api.addSiteRule).toHaveBeenCalledWith({
      host: 'ads.example',
      rule: 'block',
      user_id: 'erin',
      note: 'Too many ads',
    }),
  );
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  expect(onchanged).toHaveBeenCalledOnce();
  expect(notices.notifySuccess).toHaveBeenCalledWith('ads.example blocked for Erin.');
});

it('takes the site, the rule and the user it is opened with, and the site as text', async () => {
  const dialog = await open({ host: 'img.example', rule: 'block', user_id: 'dave' });
  expect(within(dialog).getByText('img.example')).toBeInTheDocument();
  expect(within(dialog).queryByLabelText('Site')).not.toBeInstanceOf(HTMLInputElement);
  await rule(dialog, 'Allow');
  await send(dialog, 'Allow');
  await waitFor(() =>
    expect(api.addSiteRule).toHaveBeenCalledWith({
      host: 'img.example',
      rule: 'allow',
      user_id: 'dave',
      note: '',
    }),
  );
  expect(notices.notifySuccess).toHaveBeenCalledWith("img.example allowed for Dave's chats.");
});

it.each(['', '192.0.2.7'])(
  'puts a refused site beside its field until something changes: %j',
  async (host) => {
    const text = 'Only a name can be allowed. An address can be blocked.';
    api.addSiteRule.mockRejectedValue(refusal(400, 'invalid_host', text, 'host'));
    const dialog = await open({ host });
    if (!host) await type(dialog, 'Site', '192.0.2.7');
    await send(dialog, 'Allow');
    expect(await within(dialog).findByText(text)).toBeInTheDocument();
    expect(within(dialog).queryByRole('alert')).toBeNull();
    expect(onchanged).not.toHaveBeenCalled();
    await rule(dialog, 'Block');
    expect(within(dialog).queryByText(text)).toBeNull();
  },
);

it.each([
  [409, 'blocked_site', 'Blocked by ads.example. Remove that block first.', undefined],
  // The only thing missing can be the user.
  [404, 'not_found', 'There is no such item.', 'This user no longer exists.'],
])(
  'says any other refusal in the dialog and has the page read again: %i %s',
  async (status, code, message, says) => {
    api.addSiteRule.mockRejectedValue(refusal(status, code, message));
    const dialog = await open();
    await type(dialog, 'Site', 'api.ads.example');
    await type(dialog, /^Note/, 'Needed');
    await send(dialog, 'Allow');
    expect(await within(dialog).findByRole('alert')).toHaveTextContent(says ?? message);
    expect(within(dialog).getByLabelText(/^Note/)).toHaveValue('Needed');
    expect(onchanged).toHaveBeenCalledOnce();
    expect(notices.notifySuccess).not.toHaveBeenCalled();
  },
);

it('keeps what was typed when the rule could not be sent', async () => {
  api.addSiteRule.mockRejectedValue(new Error('Failed to fetch'));
  const dialog = await open();
  await type(dialog, 'Site', 'ads.example');
  await send(dialog, 'Allow');
  expect(await within(dialog).findByRole('alert')).toHaveTextContent('Failed to fetch');
  expect(within(dialog).getByLabelText('Site')).toHaveValue('ads.example');
  expect(onchanged).not.toHaveBeenCalled();
});

it('ends the session on a send that finds none', async () => {
  api.addSiteRule.mockRejectedValue(new api.AuthError());
  const dialog = await open({ host: 'ads.example' });
  await send(dialog, 'Allow');
  await waitFor(() => expect(identity.expireSession).toHaveBeenCalled());
  expect(within(dialog).queryByRole('alert')).toBeNull();
});
