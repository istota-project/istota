/**
 * The chat card for a job's declared network requests (#1336). It renders only
 * what the server described and decides through the Settings routes, with the
 * Settings card's own confirmation for Approve all.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api, {});
import type { NetworkRequest } from '$lib/api';
import { base } from '$app/paths';
import Harness from './networkRequestCardHarness.test.svelte';

const DIGEST = 'd'.repeat(64);
const TEXT = 'Check the release pages and tell me about new versions.';

const declared = (entry: string) => ({
  entry,
  hits: 1,
  last_seen: '2026-12-20 09:14:00',
  origin: 'declared' as const,
});

function request(over: Partial<NetworkRequest> = {}): NetworkRequest {
  return {
    task_id: 204,
    room_token: 'web-1',
    subject: 'cron:release-watch',
    name: 'release-watch',
    job_id: 34,
    cron: '0 9 * * 1',
    next_run_at: '2026-12-21T09:00:00Z',
    network: {
      subject: 'cron:release-watch',
      kind: 'cron',
      label: 'Scheduled job: release-watch',
      state: 'limited',
      by_default: null,
      hosts: [],
      skills: [],
      approvals: [],
      job: {
        run_state: 'running',
        digest: DIGEST,
        once: false,
        waiting: true,
        reach: 'full',
        settable: true,
        needs_approval: { public: true, open: true },
        prompt: TEXT,
        command: '',
        skill: '',
        skill_args: '',
        publish_shared_kv: '',
        publish_shared_kv_trusted: false,
        hidden_characters: false,
      },
      waiting_on: [],
      refused: [
        declared('open'),
        declared('github.com'),
        declared('skill:browse'),
        { entry: 'cdn.example.net', hits: 2, last_seen: '2026-12-20', origin: 'runtime' },
      ],
    },
    ...over,
  };
}

/** The item as the stream's byte budget leaves it: the job's text fields dropped. */
function stubbed(): NetworkRequest {
  const full = request();
  const job = { ...full.network.job } as Record<string, unknown>;
  for (const key of ['prompt', 'command', 'skill', 'skill_args', 'publish_shared_kv']) {
    delete job[key];
  }
  return {
    ...full,
    truncated: true,
    network: { ...full.network, job: job as unknown as NetworkRequest['network']['job'] },
  };
}

const onChanged = vi.fn();

function show(value: NetworkRequest) {
  render(Harness, { props: { request: value, onChanged } });
}

beforeEach(() => {
  api.decideNetworkDeclared.mockResolvedValue({ ok: true });
  api.dismissNetworkRefusal.mockResolvedValue({ ok: true });
  api.addNetworkGrant.mockResolvedValue({ ok: true });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('NetworkRequestCard', () => {
  it('names the job and its schedule and lists what it declared', () => {
    show(request());
    const card = within(screen.getByRole('article', { name: /release-watch/ }));
    expect(card.getByText('release-watch')).toBeInTheDocument();
    expect(card.getByText(/0 9 \* \* 1/)).toBeInTheDocument();
    expect(card.getByText('Full access')).toBeInTheDocument();
    expect(card.getByText('github.com')).toBeInTheDocument();
    // A skill reads as a skill by name, the raw entry kept as its title.
    expect(card.getByTitle('skill:browse')).toHaveTextContent(/Skill\s*browse/);
    // A runtime refusal is a name a page may have chosen: never on the card.
    expect(card.queryByText('cdn.example.net')).toBeNull();
  });

  it('approves everything through the confirmation, posting the set and the digest', async () => {
    show(request());
    await fireEvent.click(screen.getByRole('button', { name: 'Approve all' }));
    const dialog = within(await screen.findByRole('dialog'));
    expect(dialog.getByText('github.com')).toBeInTheDocument();
    expect(dialog.getByText(/With browse, it can send what it holds/)).toBeInTheDocument();
    expect(dialog.getByText(TEXT)).toBeInTheDocument();
    await fireEvent.click(dialog.getByRole('button', { name: 'Approve all' }));
    await waitFor(() =>
      expect(api.decideNetworkDeclared).toHaveBeenCalledWith(
        'cron:release-watch',
        'approve',
        ['open', 'github.com', 'skill:browse'],
        DIGEST,
      ),
    );
    await waitFor(() => expect(onChanged).toHaveBeenCalled());
  });

  it('denies everything it declared', async () => {
    show(request());
    await fireEvent.click(screen.getByRole('button', { name: 'Deny all' }));
    await waitFor(() =>
      expect(api.decideNetworkDeclared).toHaveBeenCalledWith(
        'cron:release-watch',
        'deny',
        ['open', 'github.com', 'skill:browse'],
        '',
      ),
    );
    await waitFor(() => expect(onChanged).toHaveBeenCalled());
  });

  it('keeps the dialog open with the refusal when the set moved, and reads again', async () => {
    api.decideNetworkDeclared.mockRejectedValue(
      new Error("This job's requests have changed. Reload the page and read them again."),
    );
    show(request());
    await fireEvent.click(screen.getByRole('button', { name: 'Approve all' }));
    const dialog = within(await screen.findByRole('dialog'));
    await fireEvent.click(dialog.getByRole('button', { name: 'Approve all' }));
    expect(await dialog.findByText(/requests have changed/)).toBeInTheDocument();
    expect(screen.getByRole('dialog')).toBeInTheDocument();
    expect(onChanged).toHaveBeenCalled();
  });

  it('sends a stubbed item to Settings rather than approving without the text', () => {
    show(stubbed());
    expect(screen.queryByRole('button', { name: 'Approve all' })).toBeNull();
    // The reach needs the text in its dialog, so it opens Settings too.
    expect(screen.queryByRole('button', { name: 'Approve Full access' })).toBeNull();
    const reach = screen.getByRole('link', { name: 'Approve Full access in Settings' });
    expect(reach).toHaveAttribute('href', `${base}/settings/jobs?job=34`);
    // A host needs no text, so its own decision stays.
    expect(screen.getByRole('button', { name: 'Approve github.com' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Deny all' })).toBeInTheDocument();
  });

  it('links to the job in Settings', () => {
    show(request());
    expect(screen.getByRole('link', { name: 'Open in Settings' })).toHaveAttribute(
      'href',
      `${base}/settings/jobs?job=34`,
    );
  });

  it('draws nothing once nothing declared is open', () => {
    show(request({ network: { ...request().network, refused: [] } }));
    expect(screen.queryByRole('article')).toBeNull();
  });
});
