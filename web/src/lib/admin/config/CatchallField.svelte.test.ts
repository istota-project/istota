import { afterEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
const wait = vi.hoisted(() => ({ waitForMailProbe: vi.fn() }));
vi.mock('$lib/mail/mailProbe', async (importOriginal) => ({
  ...(await importOriginal<typeof import('$lib/mail/mailProbe')>()),
  waitForMailProbe: wait.waitForMailProbe,
}));
const notices = vi.hoisted(() => ({ notifyError: vi.fn() }));
vi.mock('@minot/ui/stores/notices', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@minot/ui/stores/notices')>()),
  notifyError: notices.notifyError,
}));
import type { MailProbeResult, MailProbeStage } from '$lib/api';
import { configField } from '$lib/test/adminConfig';
import CatchallField from './CatchallField.svelte';

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

function mount(editable = true) {
  const field = configField({ path: ['email', 'catchall_domain'], value: false, editor: 'bool' });
  return render(CatchallField, { props: { field, op: undefined, editable, onOp: vi.fn() } });
}

const failed: MailProbeResult = {
  ok: false,
  reason: 'unreachable',
  message: "The mail server didn't accept that username and password.",
  catchall: null,
  recipient_header: null,
  send_as: null,
  notes: [],
};

function button() {
  return screen.getByRole('button', { name: /Test the mail server|Testing/ });
}

it('says what is happening, then each answer beside its own words', async () => {
  let settle!: (value: MailProbeResult) => void;
  let stage!: (value: MailProbeStage) => void;
  wait.waitForMailProbe.mockImplementation((onStage: (value: MailProbeStage) => void) => {
    stage = onStage;
    return new Promise((resolve) => (settle = resolve));
  });
  // Also where nothing on the page can be changed.
  mount(false);
  await fireEvent.click(button());
  expect(button()).toBeDisabled();
  stage('waiting');
  expect(await screen.findByText(/for up to two minutes/)).toBeInTheDocument();
  settle({
    ...failed,
    ok: true,
    catchall: { state: 'no', message: 'No rule.' },
    recipient_header: { state: 'listed', header: 'Delivered-To', message: 'Listed.' },
    send_as: { state: 'header', message: 'From alone.' },
    notes: ['Nothing about MX.'],
  });
  for (const text of [
    'Missing',
    'No rule.',
    'Delivered-To',
    'From address only',
    'Nothing about MX.',
  ])
    expect(await screen.findByText(text)).toBeInTheDocument();
  expect(screen.queryByText(failed.message)).toBeNull();
  expect(button()).toBeEnabled();
});

it('shows why nothing was found out, and clears it for the next run', async () => {
  wait.waitForMailProbe.mockResolvedValueOnce(failed).mockResolvedValueOnce(null);
  mount();
  await fireEvent.click(button());
  expect(await screen.findByText(failed.message)).toBeInTheDocument();
  await fireEvent.click(button());
  expect(await screen.findByText(/The scheduler may not be running/)).toBeInTheDocument();
  expect(screen.queryByText(failed.message)).toBeNull();
});

it("says that somebody else's test is running", async () => {
  wait.waitForMailProbe.mockRejectedValue(new Error('Another test of the mailbox is running.'));
  mount();
  await fireEvent.click(button());
  await vi.waitFor(() =>
    expect(notices.notifyError).toHaveBeenCalledWith('Another test of the mailbox is running.'),
  );
  expect(button()).toBeEnabled();
});
