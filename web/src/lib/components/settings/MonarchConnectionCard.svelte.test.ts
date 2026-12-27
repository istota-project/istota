import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import type { ServiceCard } from '$lib/api';

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
const notices = vi.hoisted(() => ({ notifySuccess: vi.fn() }));
vi.mock('@minot/ui/stores/notices', () => notices);
await fillApiDouble(api);

import MonarchConnectionCard from './MonarchConnectionCard.svelte';

const EMAIL = 'alice@example.com';
const onChanged = vi.fn(async () => {});

function service(status: ServiceCard['status']): ServiceCard {
  return {
    service: 'monarch',
    label: 'Monarch Money',
    status,
    fields: [
      { key: 'session_id', label: 'session_id cookie', type: 'password' },
      { key: 'csrftoken', label: 'csrftoken cookie', type: 'password' },
    ],
    configured_keys: status === 'configured' ? ['csrftoken', 'session_id'] : [],
    last_updated: status === 'configured' ? '2026-12-01T10:00:00Z' : null,
  } as ServiceCard;
}

const field = (label: string) => screen.getByLabelText<HTMLInputElement>(label, { exact: false });
const press = (name: string) => fireEvent.click(screen.getByRole('button', { name }));

async function fill(values: Record<string, string>) {
  for (const [label, value] of Object.entries(values)) {
    await fireEvent.input(field(label), { target: { value } });
  }
}

function mount(status: ServiceCard['status'] = 'missing') {
  return render(MonarchConnectionCard, { service: service(status), onChanged });
}

beforeEach(() => {
  vi.clearAllMocks();
  api.monarchLogin.mockResolvedValue({ status: 'ok' });
  api.deleteSecret.mockResolvedValue({ ok: true, deleted: true });
});
afterEach(cleanup);

it('asks for the email, the password and the MFA code, and nothing about cookies', () => {
  const { container } = mount();
  expect(container.querySelectorAll('input')).toHaveLength(3);
  expect(container.querySelectorAll('.ui-card')).toHaveLength(1);
  expect(field('Email')).toBeInTheDocument();
  expect(field('Password')).toBeInTheDocument();
  expect(field('MFA code')).toBeInTheDocument();
  expect(container.textContent).not.toMatch(/cookie/i);
});

it('signs in with the authenticator code and keeps none of what was typed', async () => {
  mount();
  await fill({ Email: EMAIL, Password: 'pw', 'MFA code': '123456' });
  await press('Sign in');
  await waitFor(() => expect(onChanged).toHaveBeenCalledOnce());
  expect(api.monarchLogin).toHaveBeenCalledWith(EMAIL, 'pw', { mfaTotp: '123456' });
  expect(notices.notifySuccess).toHaveBeenCalledOnce();
  expect(field('Password').value).toBe('');
  expect(field('MFA code').value).toBe('');
});

it('takes the emailed code in the same field and sends it as an emailed code', async () => {
  api.monarchLogin.mockResolvedValueOnce({ status: 'challenge', kind: 'email_otp', message: '' });
  mount();
  await fill({ Email: EMAIL, Password: 'pw' });
  await press('Sign in');
  expect(await screen.findByText(new RegExp(`sent a code to ${EMAIL}`))).toBeInTheDocument();
  expect(screen.queryByRole('alert')).toBeNull();
  await waitFor(() => expect(field('MFA code')).toHaveFocus());

  await fill({ 'MFA code': '820512' });
  await press('Sign in');
  await waitFor(() =>
    expect(api.monarchLogin).toHaveBeenLastCalledWith(EMAIL, 'pw', { emailOtp: '820512' }),
  );
});

it('marks the code when Monarch asks for the same one again', async () => {
  api.monarchLogin.mockResolvedValue({ status: 'challenge', kind: 'mfa', message: '' });
  mount();
  await fill({ Email: EMAIL, Password: 'pw', 'MFA code': '000000' });
  await press('Sign in');
  expect(await screen.findByText(/did not accept that code/)).toBeInTheDocument();
  expect(field('MFA code')).toHaveAttribute('aria-invalid', 'true');
  expect(field('Password').value).toBe('pw');
});

it('says why a sign-in failed and lets it be tried again', async () => {
  api.monarchLogin.mockResolvedValue({ status: 'error', kind: 'auth', message: 'Wrong password' });
  mount();
  await fill({ Email: EMAIL, Password: 'pw' });
  await press('Sign in');
  expect(await screen.findByRole('alert')).toHaveTextContent('Wrong password');
  expect(onChanged).not.toHaveBeenCalled();
  expect(screen.getByRole('button', { name: 'Sign in' })).toBeEnabled();
});

it('shows a connected account without the form, and opens it to sign in again', async () => {
  const { container } = mount('configured');
  expect(screen.getByText('Connected')).toBeInTheDocument();
  expect(container.querySelector('input')).toBeNull();

  await press('Sign in again');
  expect(container.querySelectorAll('input')).toHaveLength(3);
  await press('Cancel');
  expect(container.querySelector('input')).toBeNull();
});

it('says when Monarch refused the stored session, with the form open', async () => {
  const { container } = render(MonarchConnectionCard, {
    service: { ...service('configured'), refused: true },
    onChanged,
  });
  expect(screen.getByText('Reconnect needed')).toBeInTheDocument();
  expect(screen.queryByText('Connected')).toBeNull();
  expect(container.querySelectorAll('input')).toHaveLength(3);
  expect(screen.getByRole('button', { name: 'Disconnect' })).toBeInTheDocument();
});

it('asks before it disconnects, then clears both stored values', async () => {
  mount('configured');
  await press('Disconnect');
  const dialog = await screen.findByRole('dialog', { name: 'Disconnect Monarch Money' });
  expect(api.deleteSecret).not.toHaveBeenCalled();

  await fireEvent.click(within(dialog).getByRole('button', { name: 'Disconnect' }));
  await waitFor(() => expect(onChanged).toHaveBeenCalledOnce());
  expect(api.deleteSecret.mock.calls).toEqual([
    ['monarch', 'session_id'],
    ['monarch', 'csrftoken'],
  ]);
});
