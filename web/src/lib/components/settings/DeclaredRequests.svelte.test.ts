import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
const notices = vi.hoisted(() => ({ notifyError: vi.fn() }));
vi.mock('@minot/ui/stores/notices', async (importOriginal) => ({
  ...(await importOriginal<object>()),
  notifyError: notices.notifyError,
}));
await fillApiDouble(api, {});
import { AuthError } from '$lib/api';
import Harness from './declaredRequestsHarness.test.svelte';

const job = {
  run_state: 'running',
  digest: 'a'.repeat(64),
  once: false,
  waiting: false,
  reach: 'private',
  settable: true,
  needs_approval: { public: true, open: true },
  prompt: 'Read the news and summarise it.',
  command: '',
  skill: '',
  skill_args: '',
  publish_shared_kv: '',
  publish_shared_kv_trusted: false,
  hidden_characters: false,
};

function subject(overrides = {}) {
  return {
    subject: 'cron:digest',
    kind: 'cron',
    label: 'Scheduled job: digest',
    state: 'limited',
    by_default: null,
    hosts: [],
    skills: [],
    approvals: [],
    job,
    waiting_on: [],
    refused: [],
    ...overrides,
  };
}

const declared = (entry: string) => ({
  entry,
  hits: 1,
  last_seen: '2026-12-20',
  origin: 'declared',
});
const runtime = (entry: string) => ({
  entry,
  hits: 1,
  last_seen: '2026-12-20',
  origin: 'runtime',
});

const expireSession = vi.fn();
const onChanged = vi.fn();

function show(value: object, heading?: string) {
  render(Harness, {
    props: { subject: value as never, heading, expireSession, onChanged },
  });
}

beforeEach(() => {
  api.addNetworkGrant.mockResolvedValue({ ok: true });
  api.setNetworkJobAccess.mockResolvedValue({ ok: true });
  api.dismissNetworkRefusal.mockResolvedValue({ ok: true });
  api.decideNetworkDeclared.mockResolvedValue({ ok: true });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('declared requests (#1336)', () => {
  it('renders nothing when the job declared nothing open', () => {
    show(subject({ refused: [runtime('page-chose.example.net'), declared('mail')] }));
    expect(screen.queryByRole('heading')).toBeNull();
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('takes its heading from the caller', async () => {
    show(subject({ refused: [declared('news.example.com')] }), 'What it asks for');
    expect(await screen.findByRole('heading', { name: 'What it asks for' })).toBeInTheDocument();
  });

  it('approves every declared entry at once, and never a refused one', async () => {
    show(
      subject({
        refused: [
          declared('news.example.com'),
          declared('api.example.com'),
          runtime('page-chose.example.net'),
        ],
      }),
    );
    await fireEvent.click(await screen.findByRole('button', { name: 'Approve all' }));
    const dialog = within(await screen.findByRole('dialog'));
    expect(dialog.getByText('news.example.com')).toBeInTheDocument();
    expect(dialog.queryByText('page-chose.example.net')).toBeNull();
    expect(dialog.queryByText(/approving this exact text/)).toBeNull();
    await fireEvent.click(dialog.getByRole('button', { name: 'Approve all' }));
    await waitFor(() =>
      expect(api.decideNetworkDeclared).toHaveBeenCalledWith(
        'cron:digest',
        'approve',
        ['news.example.com', 'api.example.com'],
        'a'.repeat(64),
      ),
    );
    await waitFor(() => expect(onChanged).toHaveBeenCalled());
  });

  it('shows the text and the reach warning when the set raises the reach', async () => {
    show(subject({ refused: [declared('open'), declared('news.example.com')] }));
    await fireEvent.click(await screen.findByRole('button', { name: 'Approve all' }));
    const dialog = within(await screen.findByRole('dialog'));
    expect(dialog.getByText('Full access')).toBeInTheDocument();
    expect(dialog.getByText(/Full access is unbounded/)).toBeInTheDocument();
    expect(dialog.getByText(/approving this exact text/)).toBeInTheDocument();
    expect(dialog.getByText('Read the news and summarise it.')).toBeInTheDocument();
  });

  it('warns of an unbounded skill in the set', async () => {
    show(subject({ refused: [declared('skill:browse'), declared('news.example.com')] }));
    await fireEvent.click(await screen.findByRole('button', { name: 'Approve all' }));
    const dialog = within(await screen.findByRole('dialog'));
    expect(dialog.getByText(/With browse, it can send what it holds/)).toBeInTheDocument();
  });

  it('keeps the page in step when the set moved, and says so', async () => {
    api.decideNetworkDeclared.mockRejectedValue(new Error("This job's requests have changed."));
    show(subject({ refused: [declared('news.example.com'), declared('api.example.com')] }));
    await fireEvent.click(await screen.findByRole('button', { name: 'Approve all' }));
    const dialog = within(await screen.findByRole('dialog'));
    await fireEvent.click(dialog.getByRole('button', { name: 'Approve all' }));
    expect(await dialog.findByText(/requests have changed/)).toBeInTheDocument();
    expect(onChanged).toHaveBeenCalled();
  });

  it('denies every declared entry at once', async () => {
    show(
      subject({
        refused: [declared('open'), declared('news.example.com'), runtime('x.example.net')],
      }),
    );
    await fireEvent.click(await screen.findByRole('button', { name: 'Deny all' }));
    await waitFor(() =>
      expect(api.decideNetworkDeclared).toHaveBeenCalledWith(
        'cron:digest',
        'deny',
        ['open', 'news.example.com'],
        '',
      ),
    );
  });

  it('approves a declared reach on its own through its own access dialog', async () => {
    show(subject({ refused: [declared('open')] }));
    await fireEvent.click(await screen.findByRole('button', { name: 'Approve Full access' }));
    const dialog = within(await screen.findByRole('dialog'));
    expect(dialog.getByText(/Full access is unbounded/)).toBeInTheDocument();
    expect(dialog.getByText('Read the news and summarise it.')).toBeInTheDocument();
    await fireEvent.click(dialog.getByRole('button', { name: 'Approve' }));
    await waitFor(() =>
      expect(api.setNetworkJobAccess).toHaveBeenCalledWith('cron:digest', 'open', 'a'.repeat(64)),
    );
    await waitFor(() => expect(onChanged).toHaveBeenCalled());
  });

  it('asks before granting an unbounded skill the job declared', async () => {
    show(subject({ refused: [declared('skill:browse')] }));
    await fireEvent.click(await screen.findByRole('button', { name: 'Approve skill:browse' }));
    const dialog = within(await screen.findByRole('dialog'));
    expect(dialog.getByText(/This grant is unbounded/)).toBeInTheDocument();
    expect(api.addNetworkGrant).not.toHaveBeenCalled();
    await fireEvent.click(dialog.getByRole('button', { name: 'Grant' }));
    await waitFor(() =>
      expect(api.addNetworkGrant).toHaveBeenCalledWith('cron:digest', 'skill:browse'),
    );
  });

  it('a failed per-entry decision is a notice, and an expired session signs out', async () => {
    api.dismissNetworkRefusal.mockRejectedValueOnce(new Error('That could not be saved.'));
    show(subject({ refused: [declared('news.example.com')] }));
    await fireEvent.click(await screen.findByRole('button', { name: 'Deny news.example.com' }));
    await waitFor(() =>
      expect(notices.notifyError).toHaveBeenCalledWith('That could not be saved.'),
    );
    api.addNetworkGrant.mockRejectedValueOnce(new AuthError());
    await fireEvent.click(screen.getByRole('button', { name: 'Approve news.example.com' }));
    await waitFor(() => expect(expireSession).toHaveBeenCalled());
  });
});

describe('what the chat card needs from a decision (review of #1336)', () => {
  function showDeciding(value: object, onDecided: ReturnType<typeof vi.fn>) {
    render(Harness, {
      props: { subject: value as never, expireSession, onChanged, onDecided },
    });
  }

  it('says what Approve all decided, before it reads again', async () => {
    const onDecided = vi.fn();
    showDeciding(
      subject({ refused: [declared('news.example.com'), declared('api.example.com')] }),
      onDecided,
    );
    await fireEvent.click(await screen.findByRole('button', { name: 'Approve all' }));
    const dialog = within(await screen.findByRole('dialog'));
    await fireEvent.click(dialog.getByRole('button', { name: 'Approve all' }));
    await waitFor(() =>
      expect(onDecided).toHaveBeenCalledWith('approved', ['news.example.com', 'api.example.com']),
    );
    expect(onChanged).toHaveBeenCalled();
  });

  it('says what a lone Deny decided', async () => {
    const onDecided = vi.fn();
    showDeciding(subject({ refused: [declared('news.example.com')] }), onDecided);
    await fireEvent.click(await screen.findByRole('button', { name: 'Deny news.example.com' }));
    await waitFor(() => expect(onDecided).toHaveBeenCalledWith('denied', ['news.example.com']));
  });

  it('reads again after a refused entry, and reports no decision', async () => {
    const onDecided = vi.fn();
    api.addNetworkGrant.mockRejectedValue(new Error('That address is not allowed.'));
    showDeciding(subject({ refused: [declared('news.example.com')] }), onDecided);
    await fireEvent.click(await screen.findByRole('button', { name: 'Approve news.example.com' }));
    await waitFor(() => expect(notices.notifyError).toHaveBeenCalled());
    await waitFor(() => expect(onChanged).toHaveBeenCalled());
    expect(onDecided).not.toHaveBeenCalled();
  });
});
