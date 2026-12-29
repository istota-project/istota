/**
 * The setup page's frame: unlock, the configured phase, and `?step=`.
 *
 * Named without the `+` for the reason `layout.svelte.test.ts` gives: Kit
 * reserves the prefix. The step screens themselves are later stages; here a
 * step is its card title, which is enough to tell which one is on screen.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, cleanup, screen, fireEvent, waitFor, within } from '@testing-library/svelte';
import { __history } from '../../../vitest-stubs/app-navigation';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);

import {
  getSetupState,
  unlockSetup,
  getSetupDraft,
  putSetupDraft,
  validateSetupStep,
  checkSetupConnection,
  getSetupMailDomain,
  getSetupModels,
  finishSetup,
  SetupApiError,
  type MailDomainAnswer,
  type MailProvider,
  type SetupDraft,
  type SetupDraftPatch,
  type SetupState,
} from '$lib/api';
import Page from './+page.svelte';
import { browserNavigation } from '$lib/components/setup/finishing';
import { answerFetch, STALLED } from '$lib/test/fetchAnswers';
import { pickOption, selectName } from '$lib/test/select';
import mailProviders from '$lib/mail/mailProviders.fixture.json';

const MODELS = {
  anthropic: { base_url: 'https://api.anthropic.com/v1', model: 'claude-sonnet-4-6' },
  openrouter: { base_url: 'https://openrouter.ai/api/v1', model: 'vendor/default' },
};
const CREDENTIALS = new Set([
  'password',
  'native_api_key',
  'claude_code_oauth_token',
  'anthropic_listing_key',
  'nextcloud_app_password',
  'imap_password',
  'caldav_password',
  'vpn_private_key',
  'vpn_preshared_key',
]);

function state(phase: SetupState['phase']): SetupState {
  return {
    phase,
    local: true,
    host: 'localhost:8080',
    modules_available: [],
    memory_total_mib: 8192,
    defaults: { bot_name: 'Istota', storage: 'local', profiles: ['browser'], models: MODELS },
  };
}

const SPEECH = {
  speech_models: [
    { name: 'cohere-2b', download_mb: 1433, memory_gb: 2 },
    { name: 'cohere-nano', download_mb: 462, memory_gb: 1.1 },
  ],
  speech_languages: ['Arabic', 'Polish', 'Vietnamese'],
  defaults: {
    bot_name: 'Istota',
    storage: 'local',
    profiles: ['browser'],
    speech_model: 'cohere-nano',
    models: MODELS,
  },
};

function mailAnswer(
  suggestion: Partial<MailDomainAnswer['suggestion']> = {},
  domain: Partial<MailDomainAnswer['domain']> = {},
): MailDomainAnswer {
  return {
    suggestion: { state: 'none', address: '', domain: '', reason: '', mx: [], ...suggestion },
    domain: { state: '', domain: '', mx: [], ...domain },
    ends_catchall: false,
  };
}

/** The server's draft, as `PUT /draft` keeps it: merged, credentials redacted. */
let saved: Record<string, unknown> = {};
function redacted(): SetupDraft {
  const out: SetupDraft = {};
  for (const [key, value] of Object.entries(saved)) {
    out[key] = CREDENTIALS.has(key) ? { set: Boolean(value) } : (value as SetupDraft[string]);
  }
  return out;
}
function serveDraft() {
  saved = {};
  vi.mocked(putSetupDraft).mockImplementation(async (patch: SetupDraftPatch) => {
    for (const [key, value] of Object.entries(patch)) {
      if (value === null) {
        if (!CREDENTIALS.has(key)) delete saved[key];
      } else saved[key] = value;
    }
    return { draft: redacted() };
  });
}

const currentUrl = () => __history.entries[__history.index].url;
const refused = () =>
  new SetupApiError(
    403,
    'forbidden',
    'That setup code is not valid, or it has already been used. Run `sudo istota-stack setup --web` again for a new one.',
  );

beforeEach(() => {
  vi.clearAllMocks();
  __history.reset('/setup/');
  vi.mocked(getSetupState).mockResolvedValue(state('locked'));
  vi.mocked(unlockSetup).mockResolvedValue(undefined);
  vi.mocked(getSetupDraft).mockResolvedValue({ draft: {} });
  vi.mocked(validateSetupStep).mockResolvedValue({ ok: true, fields: [] });
  vi.mocked(getSetupModels).mockResolvedValue([]);
  vi.mocked(getSetupMailDomain).mockResolvedValue(mailAnswer());
  serveDraft();
});

afterEach(cleanup);

describe('unlocking with the code from the address', () => {
  it('posts the fragment code once, clears it, and opens the first screen', async () => {
    __history.reset('/setup/#code=7KQ2M-X9D4F-H3T8W-QP6ZA');

    render(Page);

    expect(await screen.findByRole('heading', { name: 'Welcome' })).toBeInTheDocument();
    expect(unlockSetup).toHaveBeenCalledTimes(1);
    expect(unlockSetup).toHaveBeenCalledWith('7KQ2M-X9D4F-H3T8W-QP6ZA');
    expect(window.location.hash).toBe('');
    expect(currentUrl()).not.toContain('code=');
  });

  it('shows the unlock screen with the refusal when the fragment code is spent', async () => {
    __history.reset('/setup/#code=7KQ2M-X9D4F-H3T8W-QP6ZA');
    vi.mocked(unlockSetup).mockRejectedValue(refused());

    render(Page);

    expect(await screen.findByText(/already been used/)).toBeInTheDocument();
    // A regex: `Field` puts its error inside the label, so the name grows.
    expect(screen.getByLabelText(/^Setup code/)).toHaveValue('');
    expect(unlockSetup).toHaveBeenCalledTimes(1);
    expect(window.location.hash).toBe('');
  });

  it('clears a fragment code without posting it when the session is already open', async () => {
    __history.reset('/setup/#code=7KQ2M-X9D4F-H3T8W-QP6ZA');
    vi.mocked(getSetupState).mockResolvedValue(state('open'));

    render(Page);

    expect(await screen.findByRole('heading', { name: 'Welcome' })).toBeInTheDocument();
    expect(unlockSetup).not.toHaveBeenCalled();
    expect(window.location.hash).toBe('');
  });
});

describe('the unlock screen', () => {
  it('asks for the code when the address carried none', async () => {
    render(Page);

    const input = await screen.findByLabelText('Setup code');
    expect(input).toHaveAttribute('autocomplete', 'one-time-code');
    expect(screen.getByText('Where do I find this?')).toBeInTheDocument();
    expect(unlockSetup).not.toHaveBeenCalled();
  });

  it('unlocks with a typed code and opens the first screen', async () => {
    render(Page);

    const input = await screen.findByLabelText('Setup code');
    await fireEvent.input(input, { target: { value: '7kq2m x9d4f' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Continue' }));

    expect(await screen.findByRole('heading', { name: 'Welcome' })).toBeInTheDocument();
    expect(unlockSetup).toHaveBeenCalledWith('7kq2m x9d4f');
    expect(getSetupDraft).toHaveBeenCalled();
  });

  it('shows a refused code under the field and stays locked', async () => {
    vi.mocked(unlockSetup).mockRejectedValue(refused());
    render(Page);

    const input = await screen.findByLabelText('Setup code');
    await fireEvent.input(input, { target: { value: 'WRONG' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Continue' }));

    expect(await screen.findByText(/already been used/)).toBeInTheDocument();
    expect(input).toHaveAttribute('aria-invalid', 'true');
    expect(screen.queryByRole('heading', { name: 'Welcome' })).toBeNull();
    expect(getSetupDraft).not.toHaveBeenCalled();
  });

  it('refuses an empty code without asking the server', async () => {
    render(Page);

    await screen.findByLabelText('Setup code');
    await fireEvent.click(screen.getByRole('button', { name: 'Continue' }));

    expect(await screen.findByText('Enter your setup code.')).toBeInTheDocument();
    expect(unlockSetup).not.toHaveBeenCalled();
  });

  it('goes back to the unlock screen when the session is gone', async () => {
    vi.mocked(getSetupState).mockResolvedValue(state('open'));
    vi.mocked(getSetupDraft).mockRejectedValue(
      new SetupApiError(401, 'no_session', 'Setup is locked. Enter your setup code to continue.'),
    );

    render(Page);

    expect(await screen.findByLabelText('Setup code')).toBeInTheDocument();
  });
});

describe('a machine that is already set up', () => {
  it('says so and offers the sign-in page, asking nothing else', async () => {
    __history.reset('/setup/#code=7KQ2M-X9D4F-H3T8W-QP6ZA');
    vi.mocked(getSetupState).mockResolvedValue({ phase: 'configured' });

    render(Page);

    expect(await screen.findByText('Istota is already set up')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Sign in' })).toHaveAttribute('href', '/login');
    expect(unlockSetup).not.toHaveBeenCalled();
    expect(getSetupDraft).not.toHaveBeenCalled();
    expect(screen.queryByLabelText('Setup code')).toBeNull();
  });
});

describe('an unreachable setup service', () => {
  it('says so and retries on request', async () => {
    vi.mocked(getSetupState).mockRejectedValueOnce(
      new SetupApiError(0, 'unreachable', "Can't reach the setup service."),
    );

    render(Page);

    expect(await screen.findByText("Can't reach the setup service")).toBeInTheDocument();
    await fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(await screen.findByLabelText('Setup code')).toBeInTheDocument();
    expect(getSetupState).toHaveBeenCalledTimes(2);
  });
});

describe('the step in the address', () => {
  beforeEach(() => {
    vi.mocked(getSetupState).mockResolvedValue(state('open'));
  });

  it('opens the step a reload names', async () => {
    __history.reset('/setup/?step=model');

    render(Page);

    expect(await screen.findByRole('heading', { name: 'AI service' })).toBeInTheDocument();
    expect(screen.getAllByText(/Step 3 of 10/).length).toBeGreaterThan(0);
  });

  it('falls back to the first step for a step it does not know', async () => {
    __history.reset('/setup/?step=nonsense');

    render(Page);

    expect(await screen.findByRole('heading', { name: 'Welcome' })).toBeInTheDocument();
    await waitFor(() => expect(currentUrl()).toBe('/setup/?step=welcome'));
    expect(__history.entries).toHaveLength(1);
  });

  it('pushes a history entry per Next, so the browser’s Back returns', async () => {
    render(Page);
    await screen.findByRole('heading', { name: 'Welcome' });

    await fireEvent.click(screen.getByRole('button', { name: 'Next' }));
    expect(await screen.findByRole('heading', { name: 'Your account' })).toBeInTheDocument();
    expect(currentUrl()).toBe('/setup/?step=account');

    __history.back();
    expect(await screen.findByRole('heading', { name: 'Welcome' })).toBeInTheDocument();
  });

  it('moves back a step with the Back button and has none on the first', async () => {
    __history.reset('/setup/?step=account');
    render(Page);
    await screen.findByRole('heading', { name: 'Your account' });

    await fireEvent.click(screen.getByRole('button', { name: 'Back' }));
    expect(await screen.findByRole('heading', { name: 'Welcome' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Back' })).toBeNull();
  });

  it('names the bot from the draft in the header', async () => {
    vi.mocked(getSetupDraft).mockResolvedValue({ draft: { bot_name: 'Marlowe' } });

    render(Page);

    expect(await screen.findByText('Marlowe')).toBeInTheDocument();
  });
});

async function openAt(step: string) {
  vi.mocked(getSetupState).mockResolvedValue(state('open'));
  __history.reset(`/setup/?step=${step}`);
  render(Page);
}

const next = () => fireEvent.click(screen.getByRole('button', { name: 'Next' }));
// The button shows with the failed result, while Next's own request is still
// winding down and both are disabled; a person cannot click it before then.
async function continueWithoutTesting() {
  const button = await screen.findByRole('button', { name: 'Continue without testing' });
  await waitFor(() => expect(button).toBeEnabled());
  await fireEvent.click(button);
}
const type = (label: RegExp, value: string) =>
  fireEvent.input(screen.getByLabelText(label), { target: { value } });

describe('the Welcome screen', () => {
  it('starts from the bot name and the browser’s time zone', async () => {
    await openAt('welcome');
    expect(await screen.findByLabelText(/^What should your assistant be called/)).toHaveValue(
      'Istota',
    );
    expect(screen.getByLabelText(/^Time zone/)).toHaveValue(
      Intl.DateTimeFormat().resolvedOptions().timeZone,
    );
  });

  it('suggests a username from the email until one is typed', async () => {
    await openAt('welcome');
    await screen.findByLabelText(/^Your email/);
    await type(/^Your email/, 'Ada.Lovelace@example.com');
    expect(screen.getByLabelText(/^Username/)).toHaveValue('ada.lovelace');

    await type(/^Username/, 'countess');
    await type(/^Your email/, 'ada@example.com');
    expect(screen.getByLabelText(/^Username/)).toHaveValue('countess');
  });

  it('saves the answers, has the server check them, and moves on', async () => {
    await openAt('welcome');
    await screen.findByLabelText(/^Your name/);
    await type(/^Your name/, 'Ada Lovelace');
    await type(/^Your email/, 'ada@example.com');
    await next();

    expect(await screen.findByRole('heading', { name: 'Your account' })).toBeInTheDocument();
    expect(saved).toMatchObject({
      bot_name: 'Istota',
      display_name: 'Ada Lovelace',
      user_email: 'ada@example.com',
      user_id: 'ada',
    });
    expect(validateSetupStep).toHaveBeenCalledWith('welcome');
    expect(vi.mocked(putSetupDraft).mock.invocationCallOrder[0]).toBeLessThan(
      vi.mocked(validateSetupStep).mock.invocationCallOrder[0],
    );
  });

  it('shows the server’s refusals under their fields and stays', async () => {
    vi.mocked(validateSetupStep).mockResolvedValue({
      ok: false,
      fields: [
        { field: 'user_email', message: "That doesn't look like an email address." },
        { field: 'user_id', message: 'A username is up to 32 lowercase letters.' },
      ],
    });
    await openAt('welcome');
    await screen.findByLabelText(/^Your email/);
    await type(/^Your email/, 'not-an-address');
    await next();

    expect(await screen.findByText("That doesn't look like an email address.")).toBeInTheDocument();
    // The username's error opens the fold it sits in.
    expect(screen.getByText('A username is up to 32 lowercase letters.')).toBeVisible();
    expect(screen.getByLabelText(/^Your email/)).toHaveAttribute('aria-invalid', 'true');
    expect(screen.getByRole('heading', { name: 'Welcome' })).toBeInTheDocument();
    expect(currentUrl()).toBe('/setup/?step=welcome');
  });

  it('shows an error about the form as a whole in a banner', async () => {
    vi.mocked(putSetupDraft).mockRejectedValue(
      new SetupApiError(0, 'unreachable', "Can't reach the setup service."),
    );
    await openAt('welcome');
    await screen.findByLabelText(/^Your email/);
    await next();

    expect(await screen.findByText("Can't reach the setup service.")).toBeInTheDocument();
    expect(validateSetupStep).not.toHaveBeenCalled();
    expect(screen.getByRole('heading', { name: 'Welcome' })).toBeInTheDocument();
  });

  it('goes back to the unlock screen when the session is gone', async () => {
    vi.mocked(validateSetupStep).mockRejectedValue(
      new SetupApiError(401, 'no_session', 'Setup is locked. Enter your setup code to continue.'),
    );
    await openAt('welcome');
    await screen.findByLabelText(/^Your email/);
    await next();
    expect(await screen.findByLabelText('Setup code')).toBeInTheDocument();
  });
});

describe('Back', () => {
  it('keeps what was typed on a screen, saved or not', async () => {
    await openAt('welcome');
    await screen.findByLabelText(/^Your name/);
    await type(/^Your name/, 'Ada Lovelace');
    await type(/^Your email/, 'ada@example.com');
    await next();
    await screen.findByRole('heading', { name: 'Your account' });

    await type(/^Password/, 'a long enough passphrase');
    await fireEvent.click(screen.getByRole('button', { name: 'Back' }));
    await screen.findByRole('heading', { name: 'Welcome' });
    expect(screen.getByLabelText(/^Your name/)).toHaveValue('Ada Lovelace');
    expect(screen.getByLabelText(/^Your email/)).toHaveValue('ada@example.com');

    await next();
    await screen.findByRole('heading', { name: 'Your account' });
    expect(screen.getByLabelText(/^Password/)).toHaveValue('a long enough passphrase');
    // An unconfirmed password is not saved by another screen's Next.
    expect(saved).not.toHaveProperty('password');
  });
});

describe('the Your account screen', () => {
  it('refuses two different passwords without saving either', async () => {
    await openAt('account');
    await screen.findByLabelText(/^Password/);
    await type(/^Password/, 'a long enough passphrase');
    await type(/^Confirm password/, 'a different passphrase');
    await next();

    expect(await screen.findByText("The two passwords don't match.")).toBeInTheDocument();
    expect(putSetupDraft).not.toHaveBeenCalled();
    expect(validateSetupStep).not.toHaveBeenCalled();
  });

  it('saves a confirmed password and shows the server’s rule when it is refused', async () => {
    vi.mocked(validateSetupStep).mockResolvedValueOnce({
      ok: false,
      fields: [{ field: 'password', message: 'Password must be at least 12 characters' }],
    });
    await openAt('account');
    await screen.findByLabelText(/^Password/);
    await type(/^Password/, 'too short');
    await type(/^Confirm password/, 'too short');
    await next();

    expect(await screen.findByText('Password must be at least 12 characters')).toBeInTheDocument();
    expect(saved.password).toBe('too short');
    expect(validateSetupStep).toHaveBeenCalledWith('account');
    expect(screen.getByRole('heading', { name: 'Your account' })).toBeInTheDocument();
  });

  it('moves on with a password already saved and nothing typed', async () => {
    vi.mocked(getSetupDraft).mockResolvedValue({ draft: { password: { set: true } } });
    await openAt('account');
    await screen.findByLabelText(/^Password/);
    await next();
    expect(await screen.findByRole('heading', { name: 'AI service' })).toBeInTheDocument();
  });
});

describe('the AI service screen', () => {
  const passed = { ok: true, warning: false, message: 'Connected, and the model answered.' };
  const refused = { ok: false, warning: false, message: 'That API key was not accepted.' };
  const ANTHROPIC: SetupDraft = {
    brain_kind: 'native',
    native_base_url: MODELS.anthropic.base_url,
    native_model: MODELS.anthropic.model,
    native_api_key: { set: true },
  };

  it('offers the three services in order, the Anthropic key first and checked', async () => {
    await openAt('model');
    const cards = await screen.findAllByRole('radio');
    expect(cards.map((c) => c.textContent)).toEqual([
      expect.stringContaining('Anthropic API key'),
      expect.stringContaining('OpenRouter API key'),
      expect.stringContaining('Claude subscription'),
    ]);
    expect(cards[0]).toHaveAttribute('aria-checked', 'true');
    expect(cards[0].textContent).toContain('Recommended');
  });

  it('tests the key on Next and moves on when it connects', async () => {
    vi.mocked(checkSetupConnection).mockResolvedValue(passed);
    await openAt('model');
    await screen.findByLabelText(/^Anthropic API key/);
    await type(/^Anthropic API key/, 'test-key-1');
    await next();

    expect(await screen.findByRole('heading', { name: 'Models' })).toBeInTheDocument();
    expect(saved).toMatchObject({
      brain_kind: 'native',
      native_base_url: MODELS.anthropic.base_url,
      native_model: MODELS.anthropic.model,
      native_api_key: 'test-key-1',
    });
    expect(checkSetupConnection).toHaveBeenCalledWith('model');
    // The draft is saved before the test, which reads it.
    expect(vi.mocked(putSetupDraft).mock.invocationCallOrder[0]).toBeLessThan(
      vi.mocked(checkSetupConnection).mock.invocationCallOrder[0],
    );
  });

  it('stays on a failed test and offers to continue without it', async () => {
    vi.mocked(checkSetupConnection).mockResolvedValue(refused);
    await openAt('model');
    await screen.findByLabelText(/^Anthropic API key/);
    await type(/^Anthropic API key/, 'wrong-key');
    await next();

    expect(await screen.findByText('That API key was not accepted.')).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'AI service' })).toBeInTheDocument();

    await continueWithoutTesting();
    expect(await screen.findByRole('heading', { name: 'Models' })).toBeInTheDocument();
    expect(checkSetupConnection).toHaveBeenCalledTimes(1);
    expect(validateSetupStep).toHaveBeenCalledTimes(2);
  });

  it('does not test again on Next after the Test button passed', async () => {
    vi.mocked(checkSetupConnection).mockResolvedValue(passed);
    await openAt('model');
    await screen.findByLabelText(/^Anthropic API key/);
    await type(/^Anthropic API key/, 'test-key-1');
    await fireEvent.click(screen.getByRole('button', { name: 'Test' }));
    expect(await screen.findByText(passed.message)).toBeInTheDocument();

    await next();
    expect(await screen.findByRole('heading', { name: 'Models' })).toBeInTheDocument();
    expect(checkSetupConnection).toHaveBeenCalledTimes(1);
  });

  it('tests again once the key changes after a pass', async () => {
    vi.mocked(checkSetupConnection).mockResolvedValueOnce(passed).mockResolvedValueOnce(refused);
    await openAt('model');
    await screen.findByLabelText(/^Anthropic API key/);
    await type(/^Anthropic API key/, 'test-key-1');
    await fireEvent.click(screen.getByRole('button', { name: 'Test' }));
    await screen.findByText(passed.message);

    await type(/^Anthropic API key/, 'test-key-2');
    expect(screen.queryByText(passed.message)).toBeNull();
    await next();
    expect(await screen.findByText(refused.message)).toBeInTheDocument();
    expect(checkSetupConnection).toHaveBeenCalledTimes(2);
  });

  it('shows a test the server could not run under the fields it names', async () => {
    vi.mocked(checkSetupConnection).mockRejectedValue(
      new SetupApiError(400, 'incomplete', 'Fill in the fields above to test the connection.', [
        { field: 'native_api_key', message: 'Enter an API key to test.' },
      ]),
    );
    await openAt('model');
    await screen.findByLabelText(/^Anthropic API key/);
    await fireEvent.click(screen.getByRole('button', { name: 'Test' }));

    expect(await screen.findByText('Enter an API key to test.')).toBeInTheDocument();
    expect(
      screen.getByText('Fill in the fields above to test the connection.'),
    ).toBeInTheDocument();
  });

  it('switches to OpenRouter’s address and model, and asks for no model here', async () => {
    vi.mocked(checkSetupConnection).mockResolvedValue(passed);
    await openAt('model');
    await fireEvent.click(await screen.findByRole('radio', { name: /OpenRouter API key/ }));

    expect(await screen.findByLabelText(/^OpenRouter API key/)).toBeInTheDocument();
    expect(screen.queryByLabelText(/^(Main m|M)odel/)).toBeNull();
    expect(getSetupModels).not.toHaveBeenCalled();

    await type(/^OpenRouter API key/, 'or-key');
    await next();
    await screen.findByRole('heading', { name: 'Models' });
    expect(saved).toMatchObject({
      brain_kind: 'native',
      native_base_url: MODELS.openrouter.base_url,
      native_model: MODELS.openrouter.model,
      native_api_key: 'or-key',
    });
  });

  it('drops the other service’s models and key by way of a subscription too', async () => {
    vi.mocked(getSetupDraft).mockResolvedValue({
      draft: { ...ANTHROPIC, native_model_fast: 'claude-haiku-4-5' },
    });
    vi.mocked(checkSetupConnection).mockResolvedValue(passed);
    await openAt('model');
    await fireEvent.click(await screen.findByRole('radio', { name: /Claude subscription/ }));
    await fireEvent.click(screen.getByRole('radio', { name: /OpenRouter API key/ }));
    await next();
    expect(vi.mocked(putSetupDraft).mock.calls[0][0]).toMatchObject({
      native_api_key: '',
      native_model: MODELS.openrouter.model,
      native_model_fast: '',
    });
  });

  it('drops one service’s stored key on switching to the other', async () => {
    vi.mocked(getSetupDraft).mockResolvedValue({
      draft: ANTHROPIC,
    });
    vi.mocked(checkSetupConnection).mockResolvedValue(passed);
    await openAt('model');
    await fireEvent.click(await screen.findByRole('radio', { name: /OpenRouter API key/ }));
    await type(/^OpenRouter API key/, 'or-key');
    await next();
    await screen.findByRole('heading', { name: 'Models' });
    expect(vi.mocked(putSetupDraft).mock.calls[0][0]).toMatchObject({ native_api_key: 'or-key' });

    // Without a new key, the old service's is erased rather than kept.
    vi.mocked(putSetupDraft).mockClear();
    __history.back();
    await screen.findByRole('heading', { name: 'AI service' });
    await fireEvent.click(screen.getByRole('radio', { name: /Anthropic API key/ }));
    await next();
    expect(vi.mocked(putSetupDraft).mock.calls[0][0]).toMatchObject({ native_api_key: '' });
  });

  it('asks a subscription for its token and does not test it', async () => {
    await openAt('model');
    await fireEvent.click(await screen.findByRole('radio', { name: /Claude subscription/ }));
    expect(screen.getByText(/claude setup-token/)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Test' })).toBeNull();

    await type(/^Claude Code token/, 'subscription-token');
    await next();
    expect(await screen.findByRole('heading', { name: 'Models' })).toBeInTheDocument();
    expect(saved).toMatchObject({
      brain_kind: 'claude_code',
      claude_code_oauth_token: 'subscription-token',
    });
    expect(checkSetupConnection).not.toHaveBeenCalled();
  });
});

describe('the Models screen', () => {
  const OPENROUTER: SetupDraft = {
    brain_kind: 'native',
    native_base_url: MODELS.openrouter.base_url,
    native_model: MODELS.openrouter.model,
    native_api_key: { set: true },
  };
  const LISTED = [
    { id: MODELS.openrouter.model, input_price: 0.019, output_price: 0.13 },
    { id: 'vendor/dear', input_price: 2, output_price: 10 },
    { id: 'vendor/unpriced', input_price: null, output_price: null },
  ];
  const passed = { ok: true, warning: false, message: 'Connected, and the model answered.' };

  it('starts on the service’s model for everything, and Next accepts it untested', async () => {
    vi.mocked(getSetupDraft).mockResolvedValue({ draft: OPENROUTER });
    vi.mocked(getSetupModels).mockResolvedValue(LISTED);
    await openAt('models');

    expect(await screen.findByLabelText(/^Main model/)).toHaveValue(MODELS.openrouter.model);
    for (const tier of [/^Fast/, /^General/, /^Smart/]) {
      expect(screen.getByLabelText(tier)).toHaveValue('');
      expect(screen.getByLabelText(tier)).toHaveAttribute('placeholder', 'Same as the main model');
    }
    expect(getSetupModels).toHaveBeenCalledWith('openrouter');
    expect(
      await screen.findByText(/\$0\.019 in, \$0\.13 out per million tokens/),
    ).toBeInTheDocument();

    await next();
    expect(await screen.findByRole('heading', { name: 'Web address' })).toBeInTheDocument();
    expect(checkSetupConnection).not.toHaveBeenCalled();
    expect(saved.native_model_fast ?? '').toBe('');
  });

  it('saves a tier’s own model and shows its price', async () => {
    vi.mocked(getSetupDraft).mockResolvedValue({ draft: OPENROUTER });
    vi.mocked(getSetupModels).mockResolvedValue(LISTED);
    await openAt('models');
    await screen.findByText(/\$0\.019 in/);
    await type(/^Smart/, 'vendor/dear:high');
    expect(screen.getByText(/\$2\.00 in, \$10\.00 out/)).toBeInTheDocument();
    await next();
    await screen.findByRole('heading', { name: 'Web address' });
    expect(saved).toMatchObject({ native_model_smart: 'vendor/dear:high' });
    expect(checkSetupConnection).not.toHaveBeenCalled();
  });

  it('tests a changed main model before moving on', async () => {
    vi.mocked(getSetupDraft).mockResolvedValue({ draft: OPENROUTER });
    vi.mocked(checkSetupConnection)
      .mockResolvedValueOnce({ ok: false, warning: false, message: 'No such model.' })
      .mockResolvedValueOnce(passed);
    await openAt('models');
    await screen.findByLabelText(/^Main model/);
    await type(/^Main model/, 'vendor/gone');
    await next();
    expect(await screen.findByText('No such model.')).toBeInTheDocument();

    await type(/^Main model/, 'vendor/dear');
    await next();
    expect(await screen.findByRole('heading', { name: 'Web address' })).toBeInTheDocument();
    expect(checkSetupConnection).toHaveBeenCalledTimes(2);
  });

  it('warns about a model the list lacks and states no price it was not given', async () => {
    vi.mocked(getSetupDraft).mockResolvedValue({ draft: OPENROUTER });
    vi.mocked(getSetupModels).mockResolvedValue(LISTED);
    await openAt('models');
    await screen.findByText(/\$0\.019 in/);
    await type(/^Fast/, 'vendor/typo');
    expect(screen.getByText(/Not in the list of models/)).toBeInTheDocument();
    // An effort is part of a tier's model, and no part of the main one.
    await type(/^Fast/, 'vendor/dear:high');
    expect(screen.queryByText(/Not in the list of models/)).toBeNull();
    await type(/^Main model/, 'vendor/dear:high');
    expect(screen.getByText(/Not in the list of models/)).toBeInTheDocument();
    await type(/^Main model/, MODELS.openrouter.model);
    await type(/^Fast/, 'vendor/unpriced');
    expect(screen.queryByText(/Not in the list of models/)).toBeNull();
    expect(screen.getAllByText(/per million tokens/)).toHaveLength(1);
  });

  it.each([
    ['fails', () => Promise.reject(new Error('no route'))],
    ['never answers', () => new Promise<never>(() => {})],
  ])('goes on without prices when the list %s', async (_name, answer) => {
    vi.mocked(getSetupDraft).mockResolvedValue({ draft: OPENROUTER });
    vi.mocked(getSetupModels).mockImplementation(answer);
    await openAt('models');
    await screen.findByLabelText(/^Main model/);
    expect(screen.queryByText(/per million tokens/)).toBeNull();
    expect(screen.queryByText(/Not in the list/)).toBeNull();
    await next();
    expect(await screen.findByRole('heading', { name: 'Web address' })).toBeInTheDocument();
  });

  it('asks a subscription nothing and shows it no price', async () => {
    vi.mocked(getSetupDraft).mockResolvedValue({
      draft: { brain_kind: 'claude_code', claude_code_oauth_token: { set: true } },
    });
    await openAt('models');
    expect(await screen.findByText(/Your Claude plan covers the models/)).toBeInTheDocument();
    expect(screen.queryByRole('combobox')).toBeNull();
    expect(getSetupModels).not.toHaveBeenCalled();
    await next();
    expect(await screen.findByRole('heading', { name: 'Web address' })).toBeInTheDocument();
  });

  it('keeps a server of your own, and suggests nothing for it', async () => {
    const own = { ...OPENROUTER, native_base_url: 'http://192.0.2.10:8080/v1', native_model: 'm' };
    vi.mocked(getSetupDraft).mockResolvedValue({ draft: own });
    vi.mocked(checkSetupConnection).mockResolvedValue(passed);
    await openAt('model');
    expect(await screen.findByText(/a server of your own/)).toBeInTheDocument();
    for (const card of screen.getAllByRole('radio')) {
      expect(card).toHaveAttribute('aria-checked', 'false');
    }
    await next();
    expect(await screen.findByLabelText(/^Main model/)).toHaveValue('m');
    expect(getSetupModels).not.toHaveBeenCalled();
    expect(saved.native_base_url ?? own.native_base_url).toBe(own.native_base_url);
  });

  it('asks a server of your own for a key when it has none', async () => {
    const own = { ...OPENROUTER, native_base_url: 'http://192.0.2.10:8080/v1' };
    vi.mocked(getSetupDraft).mockResolvedValue({
      draft: { ...own, native_api_key: { set: false } },
    });
    vi.mocked(validateSetupStep).mockResolvedValue({
      ok: false,
      fields: [{ field: 'native_api_key', message: 'Enter your API key.' }],
    });
    await openAt('model');
    await screen.findByText(/a server of your own/);
    await next();
    expect(await screen.findByText('Enter your API key.')).toBeVisible();
    await type(/^The server's API key/, 'k');
    await next();
    expect(saved).toMatchObject({ native_api_key: 'k' });
  });

  it('goes back to the default on the AI service screen after a cleared main model', async () => {
    vi.mocked(getSetupDraft).mockResolvedValue({ draft: { ...OPENROUTER, native_model: '' } });
    vi.mocked(checkSetupConnection).mockResolvedValue(passed);
    await openAt('model');
    await screen.findByLabelText(/^OpenRouter API key/);
    await next();
    expect(await screen.findByLabelText(/^Main model/)).toHaveValue(MODELS.openrouter.model);
  });

  it('shows the server’s refusal under the field', async () => {
    vi.mocked(getSetupDraft).mockResolvedValue({ draft: OPENROUTER });
    vi.mocked(validateSetupStep).mockResolvedValue({
      ok: false,
      fields: [{ field: 'native_model', message: 'Enter a model name.' }],
    });
    await openAt('models');
    await screen.findByLabelText(/^Main model/);
    await type(/^Main model/, '');
    await next();
    expect(await screen.findByText('Enter a model name.')).toBeVisible();
    expect(checkSetupConnection).not.toHaveBeenCalled();
  });
});

describe('the Web address screen', () => {
  const pointsHere = {
    ok: true,
    warning: false,
    message: 'istota.example.com points at this server.',
  };
  const elsewhere = {
    ok: false,
    warning: true,
    message:
      'istota.example.com points at 198.51.100.7, not at this server’s address, 203.0.113.5.',
  };

  function openedFrom(host: string) {
    vi.mocked(getSetupState).mockResolvedValue({ ...state('open'), local: false, host });
    __history.reset('/setup/?step=address');
    render(Page);
  }

  it('starts on this computer when the page was opened here, and says nothing more', async () => {
    await openAt('address');
    const cards = await screen.findAllByRole('radio');
    expect(cards.map((c) => c.textContent)).toEqual([
      expect.stringContaining('Only on this computer'),
      expect.stringContaining('On the internet, at my own web address'),
      expect.stringContaining('Behind a proxy I run'),
    ]);
    expect(cards[0]).toHaveAttribute('aria-checked', 'true');
    expect(screen.queryByText(/opened this page from another computer/)).toBeNull();

    await next();
    expect(await screen.findByRole('heading', { name: 'Nextcloud' })).toBeInTheDocument();
    expect(saved).toMatchObject({ ingress: 'local', hostname: 'localhost:8080' });
    expect(validateSetupStep).toHaveBeenCalledWith('address');
  });

  it('serves this computer at the port the VM forwards, from the server', async () => {
    vi.mocked(getSetupState).mockResolvedValue({
      ...state('open'),
      host: 'localhost:8181',
      local_address: 'localhost:8181',
    });
    __history.reset('/setup/?step=address');
    render(Page);
    expect(await screen.findByText('http://127.0.0.1:8181')).toBeInTheDocument();

    const cards = await screen.findAllByRole('radio');
    await fireEvent.click(cards[1]);
    // The local address is cleared rather than offered as a web address.
    expect(await screen.findByRole('textbox')).toHaveValue('');
    await fireEvent.click(cards[0]);

    await next();
    expect(await screen.findByRole('heading', { name: 'Nextcloud' })).toBeInTheDocument();
    expect(saved).toMatchObject({ ingress: 'local', hostname: 'localhost:8181' });
  });

  it.each([
    ['app', /in the Istota app under Settings, Public Address/],
    ['cli', /istota-stack public-address/],
  ] as const)(
    'asks nothing on a Mac (%s), and says where a public address is added',
    async (mac, where) => {
      vi.mocked(getSetupState).mockResolvedValue({
        ...state('open'),
        host: 'localhost:8181',
        local_address: 'localhost:8181',
        mac,
      });
      __history.reset('/setup/?step=address');
      render(Page);
      expect(await screen.findByText(/will answer at/)).toHaveTextContent(where);
      expect(screen.queryAllByRole('radio')).toHaveLength(0);

      await next();
      expect(await screen.findByRole('heading', { name: 'Nextcloud' })).toBeInTheDocument();
      expect(saved).toMatchObject({ ingress: 'local', hostname: 'localhost:8181' });
    },
  );

  it('never offers this computer as a web address, or as where to point a name', async () => {
    await openRerunAtAnotherPort();
    const cards = await screen.findAllByRole('radio');
    await fireEvent.click(cards[1]);
    expect(await screen.findByRole('textbox')).toHaveValue('');
    expect(
      screen.getByText(/point this name at this server's public IP address/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/address, localhost/)).toBeNull();
  });

  /** A draft at a port other than the one `/state` names. */
  async function openRerunAtAnotherPort() {
    vi.mocked(getSetupState).mockResolvedValue({
      ...state('open'),
      local_address: 'localhost:8080',
    });
    vi.mocked(getSetupDraft).mockResolvedValue({
      draft: { ingress: 'local', hostname: 'localhost:9000' },
    });
    __history.reset('/setup/?step=address');
    render(Page);
  }

  it('starts on the internet when opened from another computer, and warns about this one', async () => {
    openedFrom('203.0.113.5');
    const cards = await screen.findAllByRole('radio');
    expect(cards[1]).toHaveAttribute('aria-checked', 'true');

    await fireEvent.click(cards[0]);
    expect(
      await screen.findByText(/You opened this page from another computer/),
    ).toBeInTheDocument();
  });

  it('asks for the name, says where to point it, and saves it bare', async () => {
    openedFrom('203.0.113.5:443');
    await screen.findByLabelText(/^Web address/);
    expect(
      screen.getByText(/Point this name at this server's address, 203\.0\.113\.5, with your/),
    ).toBeInTheDocument();

    await type(/^Web address/, 'https://istota.example.com/');
    await next();
    expect(await screen.findByRole('heading', { name: 'Nextcloud' })).toBeInTheDocument();
    expect(saved).toMatchObject({
      ingress: 'direct',
      hostname: 'istota.example.com',
      tls_cert_source: 'acme',
    });
  });

  it('tests the name and shows a mismatch as a warning, which does not hold Next', async () => {
    vi.mocked(checkSetupConnection).mockResolvedValue(elsewhere);
    openedFrom('203.0.113.5');
    await screen.findByLabelText(/^Web address/);
    await type(/^Web address/, 'istota.example.com');
    await fireEvent.click(screen.getByRole('button', { name: 'Test' }));

    expect(await screen.findByText(elsewhere.message)).toHaveClass('warn');
    expect(checkSetupConnection).toHaveBeenCalledWith('address');
    expect(saved).toMatchObject({ hostname: 'istota.example.com' });

    await next();
    expect(await screen.findByRole('heading', { name: 'Nextcloud' })).toBeInTheDocument();
    expect(checkSetupConnection).toHaveBeenCalledTimes(1);
  });

  it('shows a name that points here as passed', async () => {
    vi.mocked(checkSetupConnection).mockResolvedValue(pointsHere);
    openedFrom('203.0.113.5');
    await screen.findByLabelText(/^Web address/);
    await type(/^Web address/, 'istota.example.com');
    await fireEvent.click(screen.getByRole('button', { name: 'Test' }));
    expect(await screen.findByText(pointsHere.message)).toHaveClass('ok');
  });

  it('asks a proxy for its fields and shows the server’s refusals under them', async () => {
    vi.mocked(validateSetupStep).mockResolvedValue({
      ok: false,
      fields: [{ field: 'upstream_proxy', message: 'Enter your proxy’s address.' }],
    });
    await openAt('address');
    const cards = await screen.findAllByRole('radio');
    await fireEvent.click(cards[2]);
    await type(/^Web address/, 'istota.example.com');
    await type(/^Listen address/, '10.0.0.5');
    await next();

    expect(await screen.findByText('Enter your proxy’s address.')).toBeInTheDocument();
    expect(screen.getByLabelText(/^Upstream proxy address/)).toHaveAttribute(
      'aria-invalid',
      'true',
    );
    expect(saved).toMatchObject({
      ingress: 'proxied',
      hostname: 'istota.example.com',
      listen_addr: '10.0.0.5',
      listen_port: 8080,
      tls_cert_source: 'self-signed',
    });
  });
});

describe('the Nextcloud screen', () => {
  const LINES = [
    { key: 'server', ok: true, warning: false, message: 'Found Nextcloud 30.0.4.' },
    { key: 'signin', ok: true, warning: false, message: 'Signed in as istota.' },
    {
      key: 'admin',
      ok: true,
      warning: true,
      message:
        'This account is an administrator. Istota works better with an ordinary account (step 1).',
    },
    { key: 'files', ok: true, warning: false, message: 'The account’s files are reachable.' },
    { key: 'talk', ok: true, warning: false, message: 'Talk is installed.' },
    {
      key: 'user',
      ok: true,
      warning: true,
      message: 'Couldn’t find a Nextcloud user named Ada.Lovelace.',
    },
  ];
  const passed = {
    ok: true,
    warning: true,
    message: 'Signed in, and Talk is available.',
    lines: LINES,
    talk_available: true,
  };
  const noTalk = {
    ok: true,
    warning: false,
    message: 'Signed in.',
    lines: [
      LINES[0],
      LINES[1],
      {
        key: 'talk',
        ok: true,
        warning: false,
        message: 'Talk isn’t installed, so you will chat with Istota in the web app.',
      },
    ],
    talk_available: false,
  };
  const failed = {
    ok: false,
    warning: false,
    message: 'Couldn’t sign in.',
    lines: [
      LINES[0],
      {
        key: 'signin',
        ok: false,
        warning: false,
        message: 'That username and app password weren’t accepted. Check step 3.',
      },
    ],
    talk_available: false,
  };

  async function openWithWelcomeDone() {
    const welcome = { user_email: 'ada@example.com', user_id: 'ada', bot_name: 'Marlowe' };
    vi.mocked(getSetupDraft).mockResolvedValue({ draft: welcome });
    saved = { ...welcome };
    await openAt('nextcloud');
    return screen.findAllByRole('radio');
  }

  async function chooseNextcloud() {
    const cards = await openWithWelcomeDone();
    await fireEvent.click(cards[1]);
    await screen.findByLabelText(/^Nextcloud address/);
  }

  async function fillIn() {
    await type(/^Nextcloud address/, 'cloud.example.com/index.php/apps/files/');
    await type(/^The assistant's app password/, 'app-password-1');
    await type(/^Your own Nextcloud username/, 'Ada.Lovelace');
  }

  it('keeps files here by default and moves on without a test', async () => {
    const cards = await openWithWelcomeDone();
    expect(cards.map((c) => c.textContent)).toEqual([
      expect.stringContaining('Keep files on this server'),
      expect.stringContaining('Use my Nextcloud'),
    ]);
    expect(cards[0]).toHaveAttribute('aria-checked', 'true');

    await next();
    expect(await screen.findByRole('heading', { name: 'Email and calendar' })).toBeInTheDocument();
    expect(saved).toMatchObject({ storage: 'local', user_id: 'ada' });
    expect(checkSetupConnection).not.toHaveBeenCalled();
  });

  it('shows the checklist and the fields, the username field replacing the email’s', async () => {
    await chooseNextcloud();

    expect(screen.getByText(/Create a new user for your assistant/)).toHaveTextContent('“Marlowe”');
    expect(screen.getByText(/create an app password named “Istota”/)).toBeInTheDocument();
    expect(screen.getByLabelText(/^The assistant's Nextcloud username/)).toHaveValue('istota');
    // Not `ada`: the Welcome screen's guess from the email is not a Nextcloud id.
    expect(screen.getByLabelText(/^Your own Nextcloud username/)).toHaveValue('');
  });

  it('tests on Next, renders every line of the result, and saves the Nextcloud username', async () => {
    vi.mocked(checkSetupConnection).mockResolvedValue(passed);
    await chooseNextcloud();
    await fillIn();
    await next();

    expect(await screen.findByRole('heading', { name: 'Email and calendar' })).toBeInTheDocument();
    expect(checkSetupConnection).toHaveBeenCalledWith('nextcloud');
    expect(saved).toMatchObject({
      storage: 'nextcloud',
      user_id: 'Ada.Lovelace',
      nextcloud_url: 'https://cloud.example.com',
      nextcloud_public_url: 'https://cloud.example.com',
      nextcloud_username: 'istota',
      nextcloud_app_password: 'app-password-1',
      talk_enabled: true,
    });
  });

  it('keeps the files on the Nextcloud mount unless told to keep them here', async () => {
    vi.mocked(checkSetupConnection).mockResolvedValue(passed);
    await chooseNextcloud();
    const files = screen.getByRole('radiogroup', {
      name: 'Where Istota keeps its files with Nextcloud',
    });
    const cards = within(files).getAllByRole('radio');
    expect(cards[0]).toHaveAttribute('aria-checked', 'true');

    await fireEvent.click(cards[1]);
    await fillIn();
    await next();

    expect(await screen.findByRole('heading', { name: 'Email and calendar' })).toBeInTheDocument();
    expect(saved).toMatchObject({ storage: 'nextcloud', workspace: 'local' });
  });

  it('renders each line of the check in place, marked by how it went', async () => {
    vi.mocked(checkSetupConnection).mockResolvedValue(passed);
    await chooseNextcloud();
    await fillIn();
    await fireEvent.click(screen.getByRole('button', { name: 'Test' }));

    await screen.findByText(passed.message);
    const lines = [...document.querySelectorAll('[data-check-line]')];
    expect(lines.map((l) => l.getAttribute('data-check-line'))).toEqual([
      'server',
      'signin',
      'admin',
      'files',
      'talk',
      'user',
    ]);
    expect(lines.map((l) => l.textContent?.trim())).toEqual(
      LINES.map((l) => expect.stringContaining(l.message)),
    );
    expect(lines[0]).toHaveClass('ok');
    expect(lines[2]).toHaveClass('warn');
    expect(lines[5]).toHaveClass('warn');
  });

  it('offers Talk, checked, when the test finds it', async () => {
    vi.mocked(checkSetupConnection).mockResolvedValue(passed);
    await chooseNextcloud();
    expect(screen.queryByLabelText(/^Chat with Marlowe in Nextcloud Talk/)).toBeNull();
    await fillIn();
    await fireEvent.click(screen.getByRole('button', { name: 'Test' }));

    const talk = await screen.findByLabelText(/^Chat with Marlowe in Nextcloud Talk/);
    expect(talk).toBeChecked();
    await fireEvent.click(talk);
    await next();
    expect(await screen.findByRole('heading', { name: 'Email and calendar' })).toBeInTheDocument();
    expect(saved).toMatchObject({ talk_enabled: false });
    expect(checkSetupConnection).toHaveBeenCalledTimes(1);
  });

  it('turns Talk off and offers no checkbox when Nextcloud has no Talk', async () => {
    vi.mocked(checkSetupConnection).mockResolvedValue(noTalk);
    await chooseNextcloud();
    await fillIn();
    await fireEvent.click(screen.getByRole('button', { name: 'Test' }));

    expect(await screen.findByText(/chat with Istota in the web app/)).toBeInTheDocument();
    expect(screen.queryByLabelText(/^Chat with Marlowe in Nextcloud Talk/)).toBeNull();
    expect(saved).toMatchObject({ talk_enabled: false });
  });

  it('stays on a failed test, marks the failing line, and offers to continue without it', async () => {
    vi.mocked(checkSetupConnection).mockResolvedValue(failed);
    await chooseNextcloud();
    await fillIn();
    await next();

    expect(await screen.findByText(failed.lines[1].message)).toBeInTheDocument();
    expect(document.querySelector('[data-check-line="signin"]')).toHaveClass('bad');
    expect(screen.getByRole('heading', { name: 'Nextcloud' })).toBeInTheDocument();

    await continueWithoutTesting();
    expect(await screen.findByRole('heading', { name: 'Email and calendar' })).toBeInTheDocument();
    expect(checkSetupConnection).toHaveBeenCalledTimes(1);
    expect(saved).toMatchObject({ storage: 'nextcloud', talk_enabled: false });
  });

  it('shows a refused username under the Nextcloud username field', async () => {
    const message = 'Istota can’t use this username, even where Nextcloud accepts it.';
    vi.mocked(validateSetupStep).mockResolvedValue({
      ok: false,
      fields: [{ field: 'user_id', message }],
    });
    await chooseNextcloud();
    await fillIn();
    await next();

    expect(await screen.findByText(message)).toBeInTheDocument();
    expect(screen.getByLabelText(/^Your own Nextcloud username/)).toHaveAttribute(
      'aria-invalid',
      'true',
    );
    expect(checkSetupConnection).not.toHaveBeenCalled();
  });

  it('keeps an internal address apart from the one browsers use', async () => {
    vi.mocked(checkSetupConnection).mockResolvedValue(passed);
    await chooseNextcloud();
    await fillIn();
    await fireEvent.click(screen.getByText('More'));
    await type(/^Address this server uses to reach Nextcloud/, 'http://nextcloud.internal:8080/');
    await next();

    expect(await screen.findByRole('heading', { name: 'Email and calendar' })).toBeInTheDocument();
    expect(saved).toMatchObject({
      nextcloud_url: 'http://nextcloud.internal:8080',
      nextcloud_public_url: 'https://cloud.example.com',
    });
  });

  it('is not overwritten by the Welcome screen once Nextcloud holds it', async () => {
    const draft = {
      user_email: 'ada@example.com',
      user_id: 'Ada.Lovelace',
      storage: 'nextcloud',
    };
    vi.mocked(getSetupDraft).mockResolvedValue({ draft });
    saved = { ...draft };
    await openAt('welcome');
    await screen.findByLabelText(/^Your email/);
    expect(screen.queryByLabelText(/^Username/)).toBeNull();
    expect(screen.getByText(/Your username is your Nextcloud username/)).toBeInTheDocument();

    await type(/^Your email/, 'countess@example.com');
    await next();
    expect(await screen.findByRole('heading', { name: 'Your account' })).toBeInTheDocument();
    expect(saved).toMatchObject({ user_email: 'countess@example.com', user_id: 'Ada.Lovelace' });
  });

  it('gives the email’s username back on switching to keeping files here', async () => {
    await chooseNextcloud();
    await type(/^Your own Nextcloud username/, 'Ada.Lovelace');
    await fireEvent.click(screen.getAllByRole('radio')[0]);
    await next();

    expect(await screen.findByRole('heading', { name: 'Email and calendar' })).toBeInTheDocument();
    expect(saved).toMatchObject({ storage: 'local', user_id: 'ada' });
  });
});

describe('the Email and calendar screen', () => {
  const EMAIL_OK = { ok: true, warning: false, message: 'Signed in to the mail server.' };
  const EMAIL_BAD = { ok: false, warning: false, message: 'That password wasn’t accepted.' };

  async function addEmail() {
    await openAt('connections');
    await fireEvent.click((await screen.findAllByRole('button', { name: 'Add' }))[0]);
    await type(/^Email address/, 'marlowe@example.com');
    await type(/^Email password/, 'mail-password-1');
    await type(/^Incoming mail server/, 'imap.example.com');
  }

  it('offers both connections collapsed, and moves on untested with neither added', async () => {
    await openAt('connections');

    expect(await screen.findByText('Connect an email account')).toBeInTheDocument();
    expect(screen.getByText('Connect a calendar')).toBeInTheDocument();
    expect(screen.getAllByRole('button', { name: 'Add' })).toHaveLength(2);
    expect(screen.queryByLabelText(/^Incoming mail server/)).toBeNull();
    expect(
      screen.getByText(/add or change these later in Admin → Configuration/),
    ).toBeInTheDocument();

    await next();
    expect(await screen.findByRole('heading', { name: 'Features' })).toBeInTheDocument();
    expect(checkSetupConnection).not.toHaveBeenCalled();
  });

  it('tests an added email account on Next, saves it, and moves on', async () => {
    vi.mocked(checkSetupConnection).mockResolvedValue(EMAIL_OK);
    await addEmail();
    await next();

    expect(await screen.findByRole('heading', { name: 'Features' })).toBeInTheDocument();
    expect(checkSetupConnection).toHaveBeenCalledWith('email');
    expect(saved).toMatchObject({
      email_enabled: true,
      imap_user: 'marlowe@example.com',
      imap_password: 'mail-password-1',
      imap_host: 'imap.example.com',
    });
  });

  it('explains the authserv-id, says where to find it, and saves it', async () => {
    vi.mocked(checkSetupConnection).mockResolvedValue(EMAIL_OK);
    await addEmail();

    expect(screen.getByText(/before the first semicolon/)).toBeInTheDocument();
    expect(
      screen.getByText(/open the raw source of a message this mailbox received/),
    ).toBeInTheDocument();
    expect(screen.getByText(/every mail that claims to be from you waits/)).toBeInTheDocument();
    expect(screen.getByText(/ends the questions for mail that passes/)).toBeInTheDocument();
    await type(/^Mail server's authserv-id/, 'mx.example.com');
    expect(screen.getByText(/that passes your server's check runs/)).toBeInTheDocument();
    await next();

    expect(await screen.findByRole('heading', { name: 'Features' })).toBeInTheDocument();
    expect(saved).toMatchObject({ email_enabled: true, authserv_id: 'mx.example.com' });
  });

  it('stays on a failed test and offers to continue without it', async () => {
    vi.mocked(checkSetupConnection).mockResolvedValue(EMAIL_BAD);
    await addEmail();
    await next();

    expect(await screen.findByText(EMAIL_BAD.message)).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Email and calendar' })).toBeInTheDocument();
    await continueWithoutTesting();
    expect(await screen.findByRole('heading', { name: 'Features' })).toBeInTheDocument();
    expect(checkSetupConnection).toHaveBeenCalledTimes(1);
    expect(saved).toMatchObject({ email_enabled: true });
  });

  it('turns email off again with Remove', async () => {
    await addEmail();
    await fireEvent.click(screen.getByRole('button', { name: 'Remove' }));
    await next();

    expect(await screen.findByRole('heading', { name: 'Features' })).toBeInTheDocument();
    expect(saved).toMatchObject({ email_enabled: false });
    expect(checkSetupConnection).not.toHaveBeenCalled();
  });

  it('tests a calendar with its own check', async () => {
    vi.mocked(checkSetupConnection).mockResolvedValue({
      ok: true,
      warning: false,
      message: 'Found the calendar.',
    });
    await openAt('connections');
    await fireEvent.click((await screen.findAllByRole('button', { name: 'Add' }))[1]);
    await type(/^Calendar address/, 'https://calendar.example.com/dav/');
    await type(/^Calendar username/, 'ada');
    await type(/^Calendar password/, 'calendar-password-1');
    await fireEvent.click(screen.getByRole('button', { name: 'Test' }));

    expect(await screen.findByText('Found the calendar.')).toBeInTheDocument();
    expect(checkSetupConnection).toHaveBeenCalledWith('caldav');
    expect(saved).toMatchObject({ caldav_url: 'https://calendar.example.com/dav/' });
  });

  it('offers no calendar when Nextcloud was chosen', async () => {
    vi.mocked(getSetupDraft).mockResolvedValue({ draft: { storage: 'nextcloud' } });
    await openAt('connections');

    expect(await screen.findByText('Connect an email account')).toBeInTheDocument();
    expect(screen.queryByText('Connect a calendar')).toBeNull();
  });
});

describe('who hosts the mailbox', () => {
  const OFFER = {
    state: 'offer',
    reason: 'own_name',
    domain: 'istota.example.com',
    address: 'istota@istota.example.com',
  } as const;

  async function openEmail(draft: SetupDraft = {}, rerun = false) {
    vi.mocked(getSetupState).mockResolvedValue({
      ...state('open'),
      rerun,
      mail_providers: mailProviders as MailProvider[],
    });
    vi.mocked(getSetupDraft).mockResolvedValue({ draft });
    saved = { ...draft };
    __history.reset('/setup/?step=connections');
    render(Page);
    if (!draft.email_enabled)
      await fireEvent.click((await screen.findAllByRole('button', { name: 'Add' }))[0]);
    return screen.findByRole('button', { name: selectName('Who hosts the mailbox') });
  }
  const address = () => screen.getByLabelText(/^Email address/) as HTMLInputElement;

  it('fills the servers in and shows what to set up, with links that open outside', async () => {
    vi.mocked(checkSetupConnection).mockResolvedValue({ ok: true, warning: false, message: 'Ok.' });
    const select = await openEmail();
    expect(screen.queryByText(/What to set up/)).toBeNull();
    await pickOption(select, 'Purelymail');

    expect(screen.getByLabelText(/^Incoming mail server/)).toHaveValue('imap.purelymail.com');
    expect(screen.getByLabelText(/^Incoming port/)).toHaveValue('993');
    expect(screen.getByLabelText(/^Outgoing port/)).toHaveValue('465');
    expect(screen.getByText('What to set up: Purelymail').closest('details')).toHaveProperty(
      'open',
      true,
    );
    expect(screen.getByText('Only for catch-all mode')).toBeInTheDocument();
    expect(screen.getByText(/3,000 messages a day/)).toBeInTheDocument();
    for (const link of screen.getAllByRole('link', { name: 'Instructions' })) {
      expect(link).toHaveAttribute('target', '_blank');
      expect(link).toHaveAttribute('rel', 'noopener noreferrer');
    }

    await type(/^Email address/, 'istota@bot.example.com');
    await type(/^Email password/, 'mail-password-1');
    await next();
    await screen.findByRole('heading', { name: 'Features' });
    expect(saved).toMatchObject({
      email_provider: 'purelymail',
      imap_host: 'imap.purelymail.com',
      smtp_host: 'smtp.purelymail.com',
      smtp_port: 465,
    });
  });

  it('has no catch-all steps for a personal Gmail account', async () => {
    await pickOption(await openEmail(), /^Gmail/);
    expect(screen.queryByText('Only for catch-all mode')).toBeNull();
    expect(screen.getByLabelText(/^Mail server's authserv-id/)).toHaveValue('mx.google.com');
  });

  it('puts the suggested address in the field, and says what it takes', async () => {
    vi.mocked(getSetupMailDomain).mockResolvedValue(mailAnswer(OFFER));
    await openEmail();
    await waitFor(() => expect(address()).toHaveValue('istota@istota.example.com'));
    expect(screen.getByText(/only if nobody else has mail at/)).toBeInTheDocument();
  });

  it('replaces its own suggestion with the next provider, and never a typed address', async () => {
    vi.mocked(getSetupMailDomain).mockResolvedValue(mailAnswer(OFFER));
    const select = await openEmail();
    await waitFor(() => expect(address()).toHaveValue('istota@istota.example.com'));
    vi.mocked(getSetupMailDomain).mockResolvedValue(
      mailAnswer({ state: 'elsewhere', domain: 'istota.example.com', mx: ['mx.example.net'] }),
    );
    await pickOption(select, 'Fastmail');
    expect(await screen.findByText(/already has its mail at another server/)).toBeInTheDocument();
    expect(address()).toHaveValue('');

    await type(/^Email address/, 'istota@bot.example.com');
    vi.mocked(getSetupMailDomain).mockResolvedValue(mailAnswer(OFFER));
    await pickOption(select, 'Migadu');
    await waitFor(() =>
      expect(getSetupMailDomain).toHaveBeenLastCalledWith('migadu', 'istota@bot.example.com'),
    );
    expect(address()).toHaveValue('istota@bot.example.com');
  });

  it('asks before using a name whose mail server it cannot judge', async () => {
    vi.mocked(getSetupMailDomain).mockResolvedValue(
      mailAnswer({ ...OFFER, state: 'ask', reason: '', mx: ['mx.example.net'] }),
    );
    await openEmail();
    await fireEvent.click(await screen.findByRole('button', { name: 'Use this address' }));
    expect(address()).toHaveValue('istota@istota.example.com');
  });

  it('warns about a typed domain whose mail goes elsewhere, and lets it be checked again', async () => {
    const elsewhere = mailAnswer(
      {},
      { state: 'elsewhere', domain: 'bot.example.com', mx: ['mx.example.net'] },
    );
    await openEmail();
    vi.mocked(getSetupMailDomain).mockResolvedValue(elsewhere);
    await type(/^Email address/, 'istota@bot.example.com');
    await fireEvent.change(address());
    expect(await screen.findByText(/goes to mx.example.net, which is not/)).toBeInTheDocument();

    vi.mocked(getSetupMailDomain).mockResolvedValue(
      mailAnswer({}, { state: 'ok', domain: 'bot.example.com', mx: [] }),
    );
    await fireEvent.click(screen.getByRole('button', { name: 'Check again' }));
    await waitFor(() => expect(screen.queryByText(/which is not/)).toBeNull());
  });

  it('says so when the check itself fails', async () => {
    vi.mocked(getSetupMailDomain).mockRejectedValue(new Error('gone'));
    await openEmail();
    expect(await screen.findByText('Could not check the mail domain.')).toBeInTheDocument();
    expect(address()).toHaveValue('');
  });

  it('does not send a port that is no number', async () => {
    await openEmail();
    await type(/^Incoming port/, 'imaps');
    await next();
    expect(await screen.findByText('Enter a port number.')).toBeInTheDocument();
    expect(putSetupDraft).not.toHaveBeenCalled();
  });

  it('says in a re-run that another domain, or no email, ends catch-all mode', async () => {
    vi.mocked(getSetupMailDomain).mockImplementation(async (_provider, asked) => ({
      ...mailAnswer(),
      ends_catchall: !asked.endsWith('@bot.example.com'),
      shows_bot_address: asked.endsWith('@bot.example.com'),
    }));
    const kept = {
      email_enabled: true,
      email_provider: 'migadu',
      imap_user: 'istota@bot.example.com',
      bot_email: 'istota@bot.example.com',
      imap_host: 'imap.migadu.com',
    };
    await openEmail(kept, true);
    await waitFor(() => expect(getSetupMailDomain).toHaveBeenCalled());
    expect(screen.queryByText(/turns catch-all mode off/)).toBeNull();
    expect(await screen.findByText(/its own address in the raw message/)).toBeInTheDocument();
    // Folded away in a re-run, since the provider was set up long ago.
    expect(screen.getByText('What to set up: Migadu').closest('details')).toHaveProperty(
      'open',
      false,
    );
    await fireEvent.click(screen.getByRole('button', { name: 'Remove' }));
    expect(await screen.findByText(/turns catch-all mode off/)).toBeInTheDocument();
    expect(screen.queryByText(/its own address in the raw message/)).toBeNull();
  });
});

const MODULES = [
  { field: 'feeds_enabled', module: 'feeds' },
  { field: 'money_enabled', module: 'money' },
];

describe('the Features screen', () => {
  async function openFeatures(memory = 8192) {
    vi.mocked(getSetupState).mockResolvedValue({
      ...state('open'),
      modules_available: MODULES,
      memory_total_mib: memory,
    });
    __history.reset('/setup/?step=features');
    render(Page);
    return screen.findByLabelText(/^Let Istota browse the web/);
  }

  it('starts with every available feature on, the browser included', async () => {
    const browser = await openFeatures();
    expect(browser).toBeChecked();
    expect(screen.getByLabelText(/^Feeds/)).toBeChecked();
    expect(screen.getByLabelText(/^Money/)).toBeChecked();
    expect(screen.queryByLabelText(/^Health/)).toBeNull();
    expect(screen.getByText(/open websites and read them for you/)).toBeInTheDocument();
    expect(screen.queryByText(/GB of memory/)).toBeNull();

    await next();
    expect(await screen.findByRole('heading', { name: 'VPN' })).toBeInTheDocument();
    expect(saved).toMatchObject({
      feeds_enabled: true,
      money_enabled: true,
      profiles: ['browser'],
    });
  });

  it('saves a feature turned off', async () => {
    const browser = await openFeatures();
    await fireEvent.click(browser);
    await fireEvent.click(screen.getByLabelText(/^Money/));
    await next();

    expect(await screen.findByRole('heading', { name: 'VPN' })).toBeInTheDocument();
    expect(saved).toMatchObject({ money_enabled: false, profiles: [] });
  });

  it('warns about a small machine and leaves the browser on', async () => {
    const browser = await openFeatures(3072);

    expect(
      screen.getByText(
        'This server has 3 GB of memory. The browser uses up to 2 GB of it; you can turn it off if Istota runs slowly.',
      ),
    ).toBeInTheDocument();
    expect(browser).toBeChecked();
  });

  describe('the speech model', () => {
    async function openSpeech(answered: SetupDraft = {}) {
      vi.mocked(getSetupDraft).mockResolvedValue({ draft: answered });
      vi.mocked(getSetupState).mockResolvedValue({ ...state('open'), ...SPEECH });
      __history.reset('/setup/?step=features');
      render(Page);
      return screen.findByRole('radiogroup', { name: 'Speech model' });
    }
    const card = (name: RegExp) => screen.getByRole('radio', { name });

    it('starts from the one this machine has memory for, and names its languages', async () => {
      await openSpeech();
      expect(card(/^Cohere Transcribe Nano/)).toBeChecked();
      expect(card(/^Cohere Transcribe 2B/)).toHaveTextContent('1.4 GB download, 2 GB of memory');
      expect(screen.getByText(/It knows Arabic, Polish and Vietnamese\./)).toBeInTheDocument();
      await next();
      expect(await screen.findByRole('heading', { name: 'VPN' })).toBeInTheDocument();
      expect(saved).toMatchObject({ speech_model: 'cohere-nano' });
    });

    it('warns about the larger one on a machine that is small for it', async () => {
      vi.mocked(getSetupDraft).mockResolvedValue({ draft: {} });
      vi.mocked(getSetupState).mockResolvedValue({
        ...state('open'),
        ...SPEECH,
        memory_total_mib: 3900,
      });
      __history.reset('/setup/?step=features');
      render(Page);
      await screen.findByRole('radiogroup', { name: 'Speech model' });
      const warning = /has 3\.8 GB of memory\. Cohere Transcribe Nano is the safer choice/;
      expect(card(/^Cohere Transcribe Nano/)).toHaveTextContent('Recommended');
      expect(screen.queryByText(warning)).not.toBeInTheDocument();
      await fireEvent.click(card(/^Cohere Transcribe 2B/));
      expect(screen.getByText(warning)).toBeInTheDocument();
    });

    it('saves off as an empty answer', async () => {
      await openSpeech();
      await fireEvent.click(card(/^Off/));
      await next();
      expect(await screen.findByRole('heading', { name: 'VPN' })).toBeInTheDocument();
      expect(saved).toMatchObject({ speech_model: '' });
    });

    it('sends "other" for a file that was not typed, which the server refuses', async () => {
      await openSpeech();
      await fireEvent.click(card(/^Another model/));
      expect(screen.getByLabelText(/^Model file/)).toHaveValue('');
      await next();
      await waitFor(() => expect(saved).toMatchObject({ speech_model: 'other' }));
    });

    it('takes a file', async () => {
      await openSpeech();
      await fireEvent.click(card(/^Another model/));
      const file = screen.getByLabelText(/^Model file/);
      await fireEvent.input(file, { target: { value: 'maker/some-gguf/some.gguf' } });
      await next();
      expect(await screen.findByRole('heading', { name: 'VPN' })).toBeInTheDocument();
      expect(saved).toMatchObject({ speech_model: 'maker/some-gguf/some.gguf' });
    });

    it.each([
      ['', /^Off/],
      ['maker/some-gguf/some.gguf', /^Another model/],
    ])('shows an earlier answer of "%s"', async (answer, name) => {
      await openSpeech({ speech_model: answer });
      expect(card(name)).toBeChecked();
    });
  });
});

/** Every screen answered, as the server hands it back: credentials redacted. */
const ANSWERED: SetupDraft = {
  bot_name: 'Marlowe',
  display_name: 'Ada Lovelace',
  user_email: 'ada@example.com',
  timezone: 'Europe/London',
  user_id: 'ada',
  password: { set: true },
  brain_kind: 'native',
  native_base_url: MODELS.anthropic.base_url,
  native_model: 'claude-sonnet-4-6',
  native_api_key: { set: true },
  ingress: 'direct',
  hostname: 'istota.example.com',
  tls_cert_source: 'acme',
  storage: 'local',
  email_enabled: true,
  imap_host: 'imap.example.com',
  imap_user: 'marlowe@example.com',
  imap_password: { set: true },
  feeds_enabled: true,
  money_enabled: false,
  profiles: ['browser'],
};
const FINISHED = { login_url: 'https://istota.example.com/istota/login', email: 'ada@example.com' };

async function openReview(draft: SetupDraft = ANSWERED) {
  vi.mocked(getSetupState).mockResolvedValue({ ...state('open'), modules_available: MODULES });
  vi.mocked(getSetupDraft).mockResolvedValue({ draft });
  __history.reset('/setup/?step=review');
  render(Page);
  return screen.findByRole('button', { name: 'Finish setup' });
}

function reviewRow(step: string, label: string): string {
  const group = document.querySelector(`[data-review-step="${step}"]`);
  const dt = [...(group?.querySelectorAll('dt') ?? [])].find((d) => d.textContent === label);
  return dt?.nextElementSibling?.textContent ?? '';
}

// Built here because the secret scan refuses a literal key.
const wgKey = (byte: number) => btoa(String.fromCharCode(byte).repeat(32));
const wgFile = (extra = '') =>
  `[Interface]\nPrivateKey = ${wgKey(17)}\nAddress = 10.64.0.2/32, 2001:db8::2/128\n` +
  `[Peer]\nPublicKey = ${wgKey(51)}\nEndpoint = 192.0.2.10:51820\n${extra}`;

describe('the VPN screen', () => {
  async function addVpn(draft: SetupDraft = {}) {
    vi.mocked(getSetupDraft).mockResolvedValue({ draft });
    saved = { ...draft };
    await openAt('vpn');
    await fireEvent.click(await screen.findByRole('button', { name: 'Add' }));
  }

  const chooseProvider = (name: string) => choose('VPN provider', name);

  async function choose(field: string, name: string) {
    const trigger = await screen.findByLabelText(field);
    await fireEvent.pointerDown(trigger, { pointerType: 'mouse', button: 0 });
    await fireEvent.pointerUp(trigger, { pointerType: 'mouse', button: 0 });
    await fireEvent.click(trigger);
    const option = await screen.findByRole('option', { name });
    await fireEvent.pointerUp(option, { pointerType: 'mouse', button: 0 });
    await fireEvent.click(option);
    await waitFor(() => expect(trigger).toHaveTextContent(name));
  }

  async function chooseFile(text: string, name = 'server.conf') {
    await fireEvent.change(screen.getByLabelText('Choose a WireGuard file'), {
      target: { files: [new File([text], name)] },
    });
  }

  const vpnSaved = () =>
    Object.fromEntries(Object.entries(saved).filter(([field]) => field.startsWith('vpn_')));

  it('is passed with one click, and saves nothing', async () => {
    await openAt('vpn');
    expect(await screen.findByText(/Most installs don't need this/)).toBeInTheDocument();
    expect(screen.queryByLabelText('VPN provider')).toBeNull();

    await next();
    expect(await screen.findByRole('heading', { name: 'Review' })).toBeInTheDocument();
    expect(vpnSaved()).toEqual({});
    expect(reviewRow('vpn', 'VPN')).toBe('Not used');
  });

  it('fills the address and key from a file, and sends nothing else of it', async () => {
    await addVpn();
    await chooseProvider('Mullvad');
    await chooseFile(wgFile());

    expect(await screen.findByText(/Filled in the address and the key/)).toBeInTheDocument();
    expect(screen.getByLabelText('Address')).toHaveValue('10.64.0.2/32');
    expect(screen.getByLabelText(/^Private key/)).toHaveAttribute('type', 'password');
    expect(screen.queryByLabelText('Server')).toBeNull();

    await fireEvent.input(screen.getByLabelText('Websites to read through the VPN'), {
      target: { value: 'example.com\n\nexample.org, example.net' },
    });
    await fireEvent.input(screen.getByLabelText('Country it leaves from'), {
      target: { value: 'Poland, ' },
    });
    await next();
    await screen.findByRole('heading', { name: 'Review' });
    expect(vpnSaved()).toEqual({
      vpn_enabled: true,
      vpn_provider: 'mullvad',
      vpn_address: '10.64.0.2/32',
      vpn_private_key: wgKey(17),
      vpn_preshared_key: '',
      vpn_hosts: ['example.com', 'example.org', 'example.net'],
      vpn_countries: ['Poland'],
    });
    expect(reviewRow('vpn', 'Provider')).toBe('Mullvad');
    expect(reviewRow('vpn', 'Used by')).toBe('Browser, Page fetches, Feeds');
    expect(reviewRow('vpn', 'Websites')).toBe('example.com, example.org, example.net');
    expect(reviewRow('vpn', 'Leaves from')).toBe('Poland');
    expect(reviewRow('vpn', 'Private key')).toBe('set');
    expect(reviewRow('vpn', 'Preshared key')).toBe('not set');
    expect(document.body.innerHTML).not.toContain(wgKey(17));
  });

  it('starts with every part using it, and saves the ones left ticked', async () => {
    await addVpn({ vpn_provider: 'mullvad' });
    const boxes = ['Browser', 'Page fetches', 'Feeds'].map((name) => screen.getByLabelText(name));
    for (const box of boxes) expect(box).toBeChecked();
    await fireEvent.click(boxes[0]);
    await next();
    await screen.findByRole('heading', { name: 'Review' });
    expect(saved).toMatchObject({ vpn_uses: ['web_fetch', 'feeds'] });
    expect(reviewRow('vpn', 'Used by')).toBe('Page fetches, Feeds');
  });

  it('warns when nothing is left to use it, and saves an empty list', async () => {
    await addVpn({ vpn_provider: 'mullvad', vpn_uses: ['feeds'] });
    expect(screen.getByLabelText('Browser')).not.toBeChecked();
    await fireEvent.click(screen.getByLabelText('Feeds'));
    expect(screen.getByText(/every website is read directly/)).toBeInTheDocument();
    await next();
    await screen.findByRole('heading', { name: 'Review' });
    expect(saved).toMatchObject({ vpn_uses: [] });
    expect(reviewRow('vpn', 'Used by')).toBe('Nothing');
  });

  it('asks what reads do when it stays down, and saves only a change', async () => {
    await addVpn({ vpn_provider: 'mullvad' });
    expect(screen.getByLabelText('If the VPN stays down')).toHaveTextContent(
      'Read websites directly (fail open)',
    );
    await next();
    await screen.findByRole('heading', { name: 'Review' });
    expect(saved).not.toHaveProperty('vpn_when_down');
    expect(reviewRow('vpn', 'If it stays down')).toBe('Read websites directly (fail open)');
    cleanup();

    await addVpn({ vpn_provider: 'mullvad' });
    await choose('If the VPN stays down', 'Block those reads (fail closed)');
    await next();
    await screen.findByRole('heading', { name: 'Review' });
    expect(saved).toMatchObject({ vpn_when_down: 'block' });
    expect(reviewRow('vpn', 'If it stays down')).toBe('Block those reads (fail closed)');
  });

  it('reads every website through it, with exceptions', async () => {
    await addVpn();
    await chooseProvider('Mullvad');
    await chooseFile(wgFile());
    expect(screen.queryByLabelText(/^Websites to read without the VPN/)).toBeNull();
    await fireEvent.click(screen.getByLabelText('Read every website through the VPN'));
    expect(screen.queryByLabelText('Websites to read through the VPN')).toBeNull();
    await fireEvent.input(await screen.findByLabelText(/^Websites to read without the VPN/), {
      target: { value: 'example.net' },
    });
    await next();
    await screen.findByRole('heading', { name: 'Review' });
    expect(saved).toMatchObject({ vpn_all_sites: true, vpn_direct_hosts: ['example.net'] });
    expect(reviewRow('vpn', 'Websites')).toBe('All, except example.net');
  });

  it('takes the server too for another WireGuard server, and asks for no country', async () => {
    await addVpn();
    await chooseProvider('Another WireGuard server');
    await chooseFile(wgFile(`PresharedKey = ${wgKey(34)}\n`));

    await waitFor(() => expect(screen.getByLabelText('Server')).toHaveValue('192.0.2.10:51820'));
    expect(screen.getByLabelText("Server's public key")).toHaveValue(wgKey(51));
    expect(screen.queryByLabelText('Country it leaves from')).toBeNull();
    expect(screen.queryByText('More options')).toBeNull();
    await next();
    await screen.findByRole('heading', { name: 'Review' });
    expect(saved).toMatchObject({ vpn_preshared_key: wgKey(34), vpn_public_key: wgKey(51) });
    expect(reviewRow('vpn', 'Leaves from')).toBe('192.0.2.10:51820');
  });

  it('says to unpack a zip and leaves the fields alone', async () => {
    await addVpn({ vpn_provider: 'mullvad', vpn_address: '10.64.0.7/32' });
    await chooseFile('anything', 'mullvad_wireguard.zip');
    expect(await screen.findByText(/Unpack it/)).toBeInTheDocument();
    expect(screen.getByLabelText('Address')).toHaveValue('10.64.0.7/32');
  });

  it('reads pasted text on Next, and stays on text it cannot use', async () => {
    await addVpn({ vpn_provider: 'mullvad' });
    const box = screen.getByLabelText('WireGuard file');
    await fireEvent.input(box, { target: { value: 'hello' } });
    await next();
    expect(await screen.findByText(/That is not a WireGuard file/)).toBeInTheDocument();
    expect(putSetupDraft).not.toHaveBeenCalled();

    await fireEvent.input(box, { target: { value: wgFile() } });
    await next();
    await screen.findByRole('heading', { name: 'Review' });
    expect(saved).toMatchObject({ vpn_address: '10.64.0.2/32', vpn_private_key: wgKey(17) });
  });

  it('asks Windscribe for a city in place of a country', async () => {
    await addVpn({ vpn_provider: 'windscribe' });
    expect(screen.getByLabelText('City it leaves from')).toBeInTheDocument();
    expect(screen.queryByLabelText('Country it leaves from')).toBeNull();
    expect(screen.getByText(/With no city here/)).toBeInTheDocument();
  });

  it('forgets the old account when another provider is chosen', async () => {
    await addVpn({
      vpn_provider: 'mullvad',
      vpn_address: '10.64.0.2/32',
      vpn_private_key: { set: true },
      vpn_preshared_key: { set: true },
      vpn_relays: ['pl-waw-wg-101'],
      vpn_countries: ['Poland'],
      vpn_hosts: ['example.com'],
    });
    expect(screen.getByLabelText('Exact servers (optional)')).toHaveValue('pl-waw-wg-101');
    await chooseProvider('IVPN');

    expect(screen.getByLabelText('Address')).toHaveValue('');
    // Typed and then emptied again, the old key does not come back.
    await type(/^Private key/, 'x');
    await type(/^Private key/, '');
    await next();
    await screen.findByRole('heading', { name: 'Review' });
    expect(saved).toMatchObject({
      vpn_provider: 'ivpn',
      vpn_address: '',
      vpn_private_key: '',
      vpn_preshared_key: '',
      vpn_relays: [],
      vpn_countries: ['Poland'],
      vpn_hosts: ['example.com'],
    });
  });

  it('shows a stored key as set and keeps it, and Remove keeps the settings', async () => {
    const draft: SetupDraft = {
      vpn_enabled: true,
      vpn_provider: 'mullvad',
      vpn_address: '10.64.0.2/32',
      vpn_private_key: { set: true },
      vpn_hosts: ['example.com'],
    };
    vi.mocked(getSetupDraft).mockResolvedValue({ draft });
    await openAt('vpn');
    const key = await screen.findByLabelText(/^Private key/);
    expect(key).toHaveValue('');
    await fireEvent.click(screen.getByRole('button', { name: 'Remove' }));
    await next();
    await screen.findByRole('heading', { name: 'Review' });
    expect(vi.mocked(putSetupDraft).mock.calls).toEqual([[{ vpn_enabled: false }]]);
  });

  it('opens on the field a refused Finish names, a folded one included', async () => {
    vi.mocked(finishSetup).mockRejectedValue(
      new SetupApiError(
        400,
        'invalid',
        'Some answers need fixing before setup can finish.',
        [{ field: 'vpn_countries', message: 'Windscribe lists cities.', step: 'vpn' }],
        'vpn',
      ),
    );
    await fireEvent.click(
      await openReview({
        ...ANSWERED,
        vpn_enabled: true,
        vpn_provider: 'windscribe',
        vpn_countries: ['Poland'],
      }),
    );
    expect(await screen.findByRole('heading', { name: 'VPN' })).toBeInTheDocument();
    expect(screen.getByLabelText('Country it leaves from')).toHaveValue('Poland');
    expect(screen.getByText('Windscribe lists cities.')).toBeInTheDocument();
  });
});

describe('the Review screen', () => {
  it('shows every answer by screen, credentials as set', async () => {
    await openReview();

    expect(reviewRow('welcome', 'Your email')).toBe('ada@example.com');
    expect(reviewRow('welcome', 'Your username')).toBe('ada');
    expect(reviewRow('account', 'Password')).toBe('set');
    expect(reviewRow('model', 'AI service')).toBe('Anthropic API key');
    expect(reviewRow('model', 'API key')).toBe('set');
    expect(reviewRow('models', 'Main model')).toBe('claude-sonnet-4-6');
    expect(reviewRow('models', 'Fast')).toBe('Same as the main model');
    expect(reviewRow('address', 'Web address')).toBe('https://istota.example.com');
    expect(reviewRow('nextcloud', 'Files')).toBe('On this server');
    expect(reviewRow('connections', 'Email password')).toBe('set');
    expect(reviewRow('connections', 'Calendar')).toBe('Not connected');
    expect(reviewRow('features', 'On')).toBe('Feeds, Web browsing');
    expect(reviewRow('features', 'Off')).toBe('Money');
  });

  it('shows the Nextcloud username as the username, and no calendar row', async () => {
    await openReview({ ...ANSWERED, storage: 'nextcloud', user_id: 'Ada.Lovelace' });

    expect(reviewRow('welcome', 'Your username')).toBe('');
    expect(reviewRow('nextcloud', 'Your username')).toBe('Ada.Lovelace');
    expect(reviewRow('connections', 'Calendar')).toBe('');
  });

  it('shows files kept here with Nextcloud as on this server', async () => {
    await openReview({ ...ANSWERED, storage: 'nextcloud', workspace: 'local', user_id: 'ada' });
    expect(reviewRow('nextcloud', 'Files')).toBe('On this server');
    expect(reviewRow('nextcloud', 'Your username')).toBe('ada');
  });

  it('goes back to a screen from its Edit link', async () => {
    await openReview();
    await fireEvent.click(screen.getByRole('button', { name: 'Edit AI service' }));

    expect(await screen.findByRole('heading', { name: 'AI service' })).toBeInTheDocument();
    expect(currentUrl()).toBe('/setup/?step=model');
  });

  it('goes to the screen a refused Finish names, with its errors under the fields', async () => {
    vi.mocked(finishSetup).mockRejectedValue(
      new SetupApiError(
        400,
        'invalid',
        'Some answers need fixing before setup can finish.',
        [
          { field: 'password', message: 'Use at least 12 characters.', step: 'account' },
          { field: 'native_model', message: 'Enter a model name.', step: 'models' },
        ],
        'account',
      ),
    );
    await fireEvent.click(await openReview());

    expect(await screen.findByRole('heading', { name: 'Your account' })).toBeInTheDocument();
    expect(screen.getByText('Use at least 12 characters.')).toBeInTheDocument();
    expect(screen.getByLabelText(/^Password/)).toHaveAttribute('aria-invalid', 'true');
    expect(
      screen.getByText('Some answers need fixing before setup can finish.'),
    ).toBeInTheDocument();
    expect(screen.queryByText('Enter a model name.')).toBeNull();
    expect(currentUrl()).toBe('/setup/?step=account');
  });

  it('stays on Review with the reason when writing fails, so Finish can be tried again', async () => {
    vi.mocked(finishSetup).mockRejectedValueOnce(
      new SetupApiError(500, 'write_failed', 'Couldn’t save the settings: No space left on device'),
    );
    await fireEvent.click(await openReview());

    expect(
      await screen.findByText('Couldn’t save the settings: No space left on device'),
    ).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Review' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Finish setup' })).toBeEnabled();
  });
});

describe('Finishing', () => {
  const fetchMock = vi.fn();
  let assign: { mockRestore(): void } & ReturnType<typeof vi.fn>;

  beforeEach(() => {
    // Real time still passes, so the page's own awaits settle; the poll and
    // the long wait are driven by advancing the clock.
    vi.useFakeTimers({ shouldAdvanceTime: true });
    fetchMock.mockReset();
    vi.stubGlobal('fetch', fetchMock);
    assign = vi.spyOn(browserNavigation, 'assign').mockImplementation(() => {}) as never;
    vi.mocked(finishSetup).mockResolvedValue(FINISHED);
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
    assign.mockRestore();
  });

  async function finish(draft: SetupDraft = ANSWERED) {
    await fireEvent.click(await openReview(draft));
    await screen.findByText('Settings saved');
  }

  it('polls the final address and goes to its login page, email filled in, once it answers', async () => {
    fetchMock.mockRejectedValueOnce(new TypeError('Failed to fetch'));
    fetchMock.mockResolvedValue({ type: 'opaque', ok: false });
    await finish();

    expect(screen.getByText(/Starting Marlowe/)).toBeInTheDocument();
    expect(
      screen.getByText(/a few minutes the first time, while Marlowe downloads the web browser\./),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/asking for a security certificate for istota\.example\.com/),
    ).toBeInTheDocument();
    expect(fetchMock).not.toHaveBeenCalled();

    await vi.advanceTimersByTimeAsync(3000);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock).toHaveBeenCalledWith(
      'https://istota.example.com/istota/api/setup/state',
      expect.objectContaining({ mode: 'no-cors' }),
    );
    expect(assign).not.toHaveBeenCalled();

    await vi.advanceTimersByTimeAsync(3000);
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(assign).toHaveBeenCalledWith(
      'https://istota.example.com/istota/login?email=ada%40example.com',
    );
  });

  it('waits at the same address until the stack, not the setup server, answers', async () => {
    // The setup server serves the same bundle, the prerendered sign-in page
    // included, so a 200 there proves nothing; only the stack says `configured`.
    const loginUrl = `${window.location.origin}/istota/login`;
    vi.mocked(finishSetup).mockResolvedValue({ login_url: loginUrl, email: 'ada@example.com' });
    const answer = (ok: boolean, phase?: string) => ({
      type: 'basic',
      ok,
      json: async () => (phase ? { phase } : null),
    });
    fetchMock.mockResolvedValueOnce(answer(true, 'locked'));
    fetchMock.mockResolvedValueOnce(answer(false));
    fetchMock.mockResolvedValue(answer(true, 'configured'));
    await finish();

    await vi.advanceTimersByTimeAsync(3000);
    expect(fetchMock).toHaveBeenCalledWith(
      `${window.location.origin}/istota/api/setup/state`,
      expect.not.objectContaining({ mode: 'no-cors' }),
    );
    await vi.advanceTimersByTimeAsync(3000);
    expect(assign).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(3000);
    expect(assign).toHaveBeenCalledWith(`${loginUrl}?email=ada%40example.com`);
  });

  it('says it is taking longer than expected after fifteen minutes, and keeps checking', async () => {
    fetchMock.mockRejectedValue(new TypeError('Failed to fetch'));
    await finish({ ...ANSWERED, storage: 'nextcloud' });

    await vi.advanceTimersByTimeAsync(14 * 60 * 1000);
    expect(screen.queryByText('This is taking longer than expected')).toBeNull();

    await vi.advanceTimersByTimeAsync(60 * 1000);
    expect(screen.getByText('This is taking longer than expected')).toBeInTheDocument();
    expect(screen.getByText('sudo istota-stack status')).toBeInTheDocument();
    expect(screen.getByText('journalctl -u istota-certbot')).toBeInTheDocument();
    expect(screen.getByText('journalctl -u mount-nextcloud')).toBeInTheDocument();
    const polls = fetchMock.mock.calls.length;
    await vi.advanceTimersByTimeAsync(3000);
    expect(fetchMock.mock.calls.length).toBe(polls + 1);
    expect(assign).not.toHaveBeenCalled();
  });

  it('names no mount when Nextcloud keeps no files', async () => {
    fetchMock.mockRejectedValue(new TypeError('Failed to fetch'));
    await finish({ ...ANSWERED, storage: 'nextcloud', workspace: 'local' });

    await vi.advanceTimersByTimeAsync(15 * 60 * 1000);
    expect(screen.getByText('This is taking longer than expected')).toBeInTheDocument();
    expect(screen.queryByText('journalctl -u mount-nextcloud')).toBeNull();
  });

  it('says under a minute with no browser and no subscription, and asks for no certificate locally', async () => {
    vi.mocked(finishSetup).mockResolvedValue({
      login_url: 'http://127.0.0.1:8080/istota/login',
      email: 'ada@example.com',
    });
    await finish({ ...ANSWERED, ingress: 'local', hostname: 'localhost:8080', profiles: [] });

    expect(screen.getByText('This usually takes under a minute.')).toBeInTheDocument();
    expect(screen.queryByText(/security certificate/)).toBeNull();
  });
});

describe('a re-run over a configured stack', () => {
  // What the server seeds a re-run's draft with: the stack's own answers,
  // credentials redacted. `user_id` is a terminal-made id.
  const PRIOR: SetupDraft = {
    ...ANSWERED,
    user_id: 'ada_admin',
    password: { set: false },
    feeds_enabled: true,
    money_enabled: false,
    profiles: ['browser'],
  };
  const RERUN_FINISHED = { login_url: 'https://istota.example.com/istota/login' };

  async function openRerun(
    step: string,
    draft: SetupDraft = PRIOR,
    more: Partial<SetupState> = {},
  ) {
    vi.mocked(getSetupState).mockResolvedValue({
      ...state('open'),
      rerun: true,
      user_id: 'ada_admin',
      modules_available: MODULES,
      ...more,
    });
    vi.mocked(getSetupDraft).mockResolvedValue({ draft });
    saved = { ...draft };
    __history.reset(`/setup/?step=${step}`);
    render(Page);
  }

  it('is titled Change setup and goes from Welcome to the AI service, with no password screen', async () => {
    await openRerun('welcome');

    expect(await screen.findByRole('heading', { name: 'Change setup' })).toBeInTheDocument();
    expect(screen.getAllByText(/Step 1 of 9/).length).toBeGreaterThan(0);
    await next();
    expect(await screen.findByRole('heading', { name: 'AI service' })).toBeInTheDocument();
    expect(currentUrl()).toBe('/setup/?step=model');
  });

  it.each(['connections', 'review'])(
    'says on the %s screen that it leaves a trusted From: line as it is',
    async (step) => {
      await openRerun(
        step,
        { ...PRIOR, email_enabled: true, imap_host: 'imap.example.com', authserv_id: '' },
        { sender_check: { match: 'off', authserv_id: '' } },
      );

      expect(await screen.findByText(/[Tt]rust(s|ed on) (the|its) From: line/)).toBeInTheDocument();
      expect(screen.queryByText(/every mail/)).toBeNull();
    },
  );

  it('says which address choice ends a public address and which keeps it', async () => {
    await openRerun(
      'address',
      { ...PRIOR, ingress: 'local', hostname: 'localhost:8080' },
      { public_address: 'ada.example.com' },
    );
    const cards = await screen.findAllByRole('radio');
    expect(screen.getByText(/stays as it is/)).toHaveTextContent('https://ada.example.com');

    for (const card of cards.slice(1)) {
      await fireEvent.click(card);
      expect(
        await screen.findByText(
          /public address https:\/\/ada\.example\.com with istota-stack public-address/,
        ),
      ).toBeInTheDocument();
    }
    await fireEvent.click(cards[0]);
    expect(screen.queryByText(/This choice removes it/)).toBeNull();
  });

  it('falls back to the first screen for the password step in the address', async () => {
    await openRerun('account');

    expect(await screen.findByRole('heading', { name: 'Change setup' })).toBeInTheDocument();
    expect(screen.queryByLabelText(/^Password/)).toBeNull();
  });

  it('shows the username, email, name and time zone read-only on Welcome', async () => {
    await openRerun('welcome');
    await screen.findByRole('heading', { name: 'Change setup' });

    const username = screen.getByLabelText(/^Username/);
    const email = screen.getByLabelText(/^Your email/);
    expect(username).toHaveValue('ada_admin');
    expect(username).toHaveAttribute('readonly');
    expect(email).toHaveValue('ada@example.com');
    expect(email).toHaveAttribute('readonly');
    expect(screen.getByLabelText(/^Your name/)).toHaveAttribute('readonly');
    expect(screen.getByLabelText(/^Time zone/)).toHaveValue('Europe/London');
    expect(screen.getByLabelText(/^Time zone/)).toHaveAttribute('readonly');
    expect(screen.getByText(/Change these in Settings/)).toBeInTheDocument();
    // The assistant's name is still a question.
    expect(screen.getByLabelText(/^What should your assistant be called/)).not.toHaveAttribute(
      'readonly',
    );

    // Typing at the email changes nothing, so the username does not follow it.
    await type(/^Your email/, 'countess@example.com');
    await next();
    await screen.findByRole('heading', { name: 'AI service' });
    expect(saved).toMatchObject({ user_email: 'ada@example.com', user_id: 'ada_admin' });
  });

  it('leaves the username alone when storage is toggled on the Nextcloud screen', async () => {
    await openRerun('nextcloud');
    const cards = await screen.findAllByRole('radio');

    await fireEvent.click(cards[1]);
    const own = await screen.findByLabelText(/^Your own Nextcloud username/);
    expect(own).toHaveValue('ada_admin');
    expect(own).toHaveAttribute('readonly');

    await fireEvent.click(screen.getAllByRole('radio')[0]);
    await next();
    expect(await screen.findByRole('heading', { name: 'Email and calendar' })).toBeInTheDocument();
    expect(saved).toMatchObject({ storage: 'local', user_id: 'ada_admin' });
  });

  it('shows the module toggles as they are and read-only, the browser still a choice', async () => {
    await openRerun('features');
    const browser = await screen.findByLabelText(/^Let Marlowe browse the web/);

    expect(screen.getByLabelText(/^Feeds/)).toBeChecked();
    expect(screen.getByLabelText(/^Feeds/)).toBeDisabled();
    expect(screen.getByLabelText(/^Money/)).not.toBeChecked();
    expect(screen.getByLabelText(/^Money/)).toBeDisabled();
    expect(screen.getByText(/Change these in Settings/)).toBeInTheDocument();
    expect(browser).toBeEnabled();

    await fireEvent.click(browser);
    await next();
    await screen.findByRole('heading', { name: 'VPN' });
    expect(saved).toMatchObject({ feeds_enabled: true, money_enabled: false, profiles: [] });
  });

  it('reviews without a password group and shows the username', async () => {
    await openRerun('review');
    await screen.findByRole('button', { name: 'Finish setup' });

    expect(document.querySelector('[data-review-step="account"]')).toBeNull();
    expect(reviewRow('welcome', 'Your username')).toBe('ada_admin');
  });

  describe('finishing', () => {
    beforeEach(() => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new TypeError('Failed to fetch')));
      vi.mocked(finishSetup).mockResolvedValue(RERUN_FINISHED);
    });

    afterEach(() => {
      vi.useRealTimers();
      vi.unstubAllGlobals();
    });

    it('gives up on a poll left on a dead connection and asks again', async () => {
      const fetch = answerFetch(STALLED);
      await openRerun('review');
      await fireEvent.click(await screen.findByRole('button', { name: 'Finish setup' }));
      await screen.findByText('Settings saved');
      await vi.advanceTimersByTimeAsync(20_000);
      expect(fetch.mock.calls.length).toBeGreaterThan(1);
    });

    it('says the stack is restarting, not that it is starting for the first time', async () => {
      await openRerun('review');
      await fireEvent.click(await screen.findByRole('button', { name: 'Finish setup' }));
      await screen.findByText('Settings saved');

      expect(screen.getByText(/saved and Marlowe is restarting/)).toBeInTheDocument();
      expect(screen.getByText(/Restarting Marlowe/)).toBeInTheDocument();
      expect(screen.getByText(/You sign in as before/)).toBeInTheDocument();
      expect(screen.queryByText(/the first time/)).toBeNull();
    });
  });
});
