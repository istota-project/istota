import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { page } from '../../../../vitest-stubs/app-state.svelte';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { tick } from 'svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import {
  configCatalogue,
  configField,
  configModelField,
  configPreview,
  configRequest,
  configSecret,
  configView,
} from '$lib/test/adminConfig';
import type {
  AdminConfigField,
  AdminConfigView,
  AdminServarrConnection,
  ConfigProblem,
  ConfigRequest,
  ConfigSecretFile,
  MailDomainAnswer,
  MailProvider,
  User,
} from '$lib/api';

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);

import Harness from '$lib/currentUserHarness.test.svelte';
import Page from './+page.svelte';
import Layout from '../+layout.svelte';
import mailProviders from '$lib/mail/mailProviders.fixture.json';
import { pickOption, selectName } from '$lib/test/select';

const user = { username: 'alice', display_name: 'Alice', is_admin: true } as User;

function mount(view: AdminConfigView, history: ConfigRequest[] = []) {
  api.getAdminConfig.mockResolvedValue(view);
  api.listConfigRequests.mockResolvedValue(history);
  render(Harness, { props: { user, component: Page, layout: Layout } });
}

const imapHost = configField({ path: ['email', 'imap_host'], value: 'old', in_file: true });

beforeEach(() => {
  page.url = new URL('http://localhost/istota/admin/config');
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('the mail provider', () => {
  const email = [
    configField({ path: ['email', 'provider'], in_file: false }),
    imapHost,
    configField({ path: ['email', 'imap_port'], value: 993, default: 993, editor: 'int' }),
    configField({
      path: ['email', 'smtp_port'],
      value: 587,
      default: 587,
      editor: 'int',
      in_file: true,
    }),
    configField({ path: ['email', 'imap_user'] }),
    configField({ path: ['email', 'bot_email'] }),
  ];
  const answer: MailDomainAnswer = {
    suggestion: {
      state: 'offer',
      reason: 'own_name',
      domain: 'istota.example.com',
      address: 'istota@istota.example.com',
      mx: [],
    },
    domain: { state: '', domain: '', mx: [] },
  };
  const box = (name: string) => screen.getByRole('textbox', { name });

  it('fills in the servers as pending changes, and Undo takes them back', async () => {
    api.getAdminMailDomain.mockResolvedValue(answer);
    mount(configView(email, { mail_providers: mailProviders as MailProvider[] }));
    const select = await screen.findByRole('button', { name: selectName('provider') });
    // Nothing is asked of DNS by opening the page.
    expect(api.getAdminMailDomain).not.toHaveBeenCalled();
    await pickOption(select, 'Purelymail');

    expect(box('imap_host')).toHaveValue('imap.purelymail.com');
    expect(screen.getByRole('spinbutton', { name: 'smtp_port' })).toHaveValue(465);
    expect(screen.getByText('What to set up: Purelymail')).toBeInTheDocument();
    expect(api.getAdminMailDomain).toHaveBeenCalledWith('purelymail', '');

    await fireEvent.click(await screen.findByRole('button', { name: 'Use this address' }));
    expect(box('bot_email')).toHaveValue('istota@istota.example.com');
    expect(box('imap_user')).toHaveValue('istota@istota.example.com');

    await fireEvent.click(screen.getAllByRole('button', { name: 'Undo' })[0]);
    expect(box('imap_host')).toHaveValue('old');
    expect(screen.getByRole('spinbutton', { name: 'smtp_port' })).toHaveValue(587);
    expect(box('bot_email')).toHaveValue('istota@istota.example.com');
  });

  it('is an ordinary text field where the server sends no list', async () => {
    mount(configView(email));
    expect(await screen.findByRole('textbox', { name: 'provider' })).toBeInTheDocument();
  });
});

describe('banners', () => {
  it('says why the page is read-only when there is no applier', async () => {
    mount(
      configView([imapHost], {
        editable: false,
        applier: {
          kind: 'none',
          available: false,
          reason: 'This install has no config applier; changes are made on the host.',
        },
      }),
    );
    expect(await screen.findByText('Read-only: changes are made on the host')).toBeInTheDocument();
    await fireEvent.click(screen.getByText('Read-only: changes are made on the host'));
    expect(screen.getByText(/has no config applier/)).toBeInTheDocument();
    expect(screen.queryByRole('textbox', { name: 'imap_host' })).toBeNull();
    expect(screen.getByText('old')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Review changes' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Discard' })).toBeNull();
  });

  it('names the plan that manages a resource', async () => {
    const view = configView([imapHost]);
    view.managed.secrets = { managed: true, source: 'ansible', at: null };
    mount(view);
    expect(
      await screen.findByText('The deployment credentials is managed by ansible'),
    ).toBeInTheDocument();
    expect(screen.getByText(/next run of ansible would revert/)).toBeInTheDocument();
  });

  it('lists the problems the current file has to fix first', async () => {
    mount(
      configView([imapHost], {
        problems: [
          {
            kind: 'discarded',
            path: ['scheduler', 'talk_poll_timeout'],
            message: 'must be positive',
            blocking: true,
          },
        ],
      }),
    );
    expect(await screen.findByText('config.toml: 1 problem to fix first')).toBeInTheDocument();
    expect(screen.getByText('scheduler.talk_poll_timeout')).toBeInTheDocument();
  });

  it('says everything about config.toml in one banner, coloured by the worst part', async () => {
    const view = configView([imapHost, credentialField(twilioPath, true)], {
      has_comments: true,
      secrets: [fileSecret(twilioPath, { set: true, source: 'inline' })],
      problems: [
        { kind: 'discarded', path: ['a'], message: 'must be positive', blocking: true },
        moveProblem(twilioPath),
        {
          kind: 'unknown',
          path: ['web', 'x'],
          message: 'is ignored',
          blocking: false,
          action: 'unset',
        },
      ],
    });
    view.managed.config = { managed: true, source: 'ansible', at: null };
    mount(view);
    const title =
      'config.toml: 1 problem to fix first, 1 credential in plain text, 1 warning, ' +
      'managed by ansible, comments are not kept';
    expect(await screen.findByText(title)).toBeInTheDocument();
    expect(document.querySelectorAll('.ui-alert-bordered')).toHaveLength(1);
    expect(document.querySelector('.ui-alert-bordered')).toHaveClass('alert-danger');
    expect(screen.queryByText('config.toml is managed by ansible')).toBeNull();
    expect(screen.getByText('Move to secret file')).toBeInTheDocument();
    expect(screen.getByText('Remove')).toBeInTheDocument();
  });

  it('starts collapsed when the comments are all it has to say', async () => {
    mount(configView([imapHost], { has_comments: true }));
    const title = await screen.findByText('config.toml: comments are not kept');
    expect(title.closest('.ui-alert-bordered')).toHaveClass('alert-info');
    expect(screen.queryByText(/Istota's own layout/)).toBeNull();
    await fireEvent.click(title);
    expect(screen.getByText(/Istota's own layout/)).toBeInTheDocument();
  });
});

describe('the change set', () => {
  it('counts edits in the app bar and reviews them as one change set', async () => {
    const secret = configField({
      path: ['email', 'imap_password'],
      secret: true,
      set: true,
      value: null,
      editor: 'secret',
      credential: { kind: 'file', name: 'istota_email_imap_password' },
    });
    mount(configView([imapHost, secret]));
    await fireEvent.input(await screen.findByLabelText('imap_host'), {
      target: { value: 'new' },
    });
    await fireEvent.input(screen.getByLabelText('imap_password'), { target: { value: 'pw' } });
    const header = document.querySelector('.header-tools') as HTMLElement;
    expect(header).not.toBeNull();
    expect(within(header).getByText('2 changes')).toBeInTheDocument();
    expect(within(header).getByRole('button', { name: 'Discard' })).toBeInTheDocument();

    api.previewConfigChange.mockResolvedValue(configPreview());
    await fireEvent.click(within(header).getByRole('button', { name: 'Review changes' }));
    await waitFor(() =>
      expect(api.previewConfigChange).toHaveBeenCalledWith({
        base_digest: 'digest-1',
        ops: [{ op: 'set', path: ['email', 'imap_host'], value: 'new' }],
        raw: null,
        secrets: { istota_email_imap_password: 'pw' },
      }),
    );
  });

  it('discards the change set', async () => {
    mount(configView([imapHost]));
    await screen.findByLabelText('imap_host');
    expect(screen.getByRole('button', { name: 'Review changes' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Discard' })).toBeDisabled();
    await fireEvent.input(await screen.findByLabelText('imap_host'), {
      target: { value: 'new' },
    });
    await fireEvent.click(screen.getByRole('button', { name: 'Discard' }));
    expect(screen.queryByText('1 change')).toBeNull();
    expect((screen.getByLabelText('imap_host') as HTMLInputElement).value).toBe('old');
    expect(screen.getByRole('button', { name: 'Review changes' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Discard' })).toBeDisabled();
  });

  it('reloads on a changed file and keeps the edits that still apply', async () => {
    const port = configField({ path: ['web', 'port'], value: 8766, editor: 'int' });
    mount(configView([imapHost, port]));
    await fireEvent.input(await screen.findByLabelText('imap_host'), {
      target: { value: 'new' },
    });
    await fireEvent.input(screen.getByLabelText('port'), { target: { value: '9000' } });

    api.previewConfigChange.mockRejectedValue(
      new api.ConfigChangeError('changed', 409, 'config_changed', { digest: 'digest-2' }),
    );
    api.getAdminConfig.mockResolvedValue(
      configView(
        [
          imapHost,
          configField({
            path: ['web', 'port'],
            value: 8766,
            editor: 'readonly',
            read_only_reason: 'host',
          }),
        ],
        { document_digest: 'digest-2' },
      ),
    );
    await fireEvent.click(screen.getByRole('button', { name: 'Review changes' }));
    expect(await screen.findByText(/1 of your changes no longer apply/)).toBeInTheDocument();
    expect(screen.getByText('1 change')).toBeInTheDocument();
    expect((screen.getByLabelText('imap_host') as HTMLInputElement).value).toBe('new');
  });

  it('edits a credential no config key reads', async () => {
    mount(
      configView([imapHost], {
        secrets: [
          configSecret({
            name: 'anthropic_api_key',
            label: 'Anthropic API key',
            config_key: null,
          }),
        ],
      }),
    );
    await fireEvent.input(await screen.findByLabelText(/^anthropic_api_key/), {
      target: { value: 'k' },
    });
    expect(screen.getByText('1 change')).toBeInTheDocument();
  });

  it('offers the model-listing key with the daemon unheard from as unknown here', async () => {
    mount(
      configView([imapHost], {
        secrets: [
          configSecret({
            name: 'istota_anthropic_listing_key',
            label: "Anthropic model-listing key, used only to list Anthropic's models",
            config_key: null,
            set: false,
            source: 'unknown',
          }),
        ],
      }),
    );
    await fireEvent.input(await screen.findByLabelText(/^istota_anthropic_listing_key/), {
      target: { value: 'k' },
    });
    expect(screen.getByText('Unknown here')).toBeInTheDocument();
    expect(screen.queryByText('Not set')).toBeNull();
    expect(screen.getByText('1 change')).toBeInTheDocument();
  });

  it('shows a credential no config key reads in the section it belongs to', async () => {
    const model = configField({ path: ['brain', 'claude_code', 'model'], value: 'sonnet' });
    mount(
      configView([imapHost, model], {
        secrets: [
          configSecret({
            name: 'claude_code_oauth_token',
            label: 'Claude Code OAuth token',
            config_key: null,
            section: 'brain.claude_code',
          }),
        ],
      }),
    );
    const input = await screen.findByLabelText(/^claude_code_oauth_token/);
    const section = input.closest('section') as HTMLElement;
    expect(
      within(section).getByRole('heading', { name: '[brain.claude_code]' }),
    ).toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: 'Credentials' })).toBeNull();
  });

  it('draws a credential held inside a table field in that section (#1358)', async () => {
    const providers = configField({
      path: ['providers'],
      type: 'dict',
      editor: 'table',
      value: {},
      toml: '',
    });
    mount(
      configView([imapHost], {
        sections: [
          { key: 'email', label: '[email]', fields: [imapHost] },
          { key: 'providers', label: '[providers]', fields: [providers] },
        ],
        secrets: [
          configSecret({
            name: 'istota_provider_openrouter_api_key',
            config_key: 'providers.openrouter.api_key',
            section: 'providers',
            set: true,
            source: 'file',
          }),
          configSecret({
            name: 'istota_provider_openrouter_extra_headers',
            config_key: 'providers.openrouter.extra_headers',
            section: 'providers',
          }),
        ],
      }),
    );
    const input = await screen.findByLabelText(/^istota_provider_openrouter_api_key/);
    const section = input.closest('section') as HTMLElement;
    expect(within(section).getByRole('heading', { name: '[providers]' })).toBeInTheDocument();
    expect(within(section).getByText('Set')).toBeInTheDocument();
    expect(
      within(section).getByLabelText(/^istota_provider_openrouter_extra_headers/),
    ).toBeInTheDocument();

    await fireEvent.input(input, { target: { value: 'fixture-key' } });
    api.previewConfigChange.mockResolvedValue(configPreview());
    await fireEvent.click(screen.getByRole('button', { name: 'Review changes' }));
    await waitFor(() => expect(api.previewConfigChange).toHaveBeenCalled());
    expect(api.previewConfigChange.mock.calls.at(-1)?.[0]).toMatchObject({
      ops: [],
      secrets: { istota_provider_openrouter_api_key: 'fixture-key' },
    });
  });
});

describe('the current file', () => {
  it('removes an unknown key and a credential also set inline', async () => {
    mount(
      configView([imapHost], {
        problems: [
          {
            kind: 'unknown',
            path: ['web', 'typo_key'],
            message: '[config] web.typo_key is not a recognised key and is ignored',
            blocking: false,
            action: 'unset',
          },
          {
            kind: 'warning',
            path: ['email', 'imap_password'],
            message: 'email.imap_password is also set in config.toml, where it is ignored',
            blocking: false,
            action: 'unset',
          },
          { kind: 'retired', path: ['old'], message: 'retired, inside a list', blocking: false },
        ],
      }),
    );
    expect(await screen.findByText('config.toml: 3 warnings')).toBeInTheDocument();
    expect(screen.getByText(/inside a list/)).toBeInTheDocument();
    const removes = screen.getAllByRole('button', { name: 'Remove' });
    expect(removes).toHaveLength(2);
    await fireEvent.click(removes[0]);
    await fireEvent.click(removes[1]);
    expect(screen.getByText('2 changes')).toBeInTheDocument();
    expect(screen.getAllByRole('button', { name: 'Keep' })).toHaveLength(2);

    api.previewConfigChange.mockResolvedValue(configPreview());
    await fireEvent.click(screen.getByRole('button', { name: 'Review changes' }));
    await waitFor(() =>
      expect(api.previewConfigChange).toHaveBeenCalledWith(
        expect.objectContaining({
          ops: [
            { op: 'unset', path: ['web', 'typo_key'] },
            { op: 'unset', path: ['email', 'imap_password'] },
          ],
          raw: null,
        }),
      ),
    );
  });

  it('moves a credential held only inline into its secret file', async () => {
    mount(
      configView([imapHost], {
        problems: [
          {
            kind: 'warning',
            path: ['sms', 'twilio', 'auth_token'],
            message: 'sms.twilio.auth_token is stored in config.toml in plain text',
            blocking: false,
            action: 'move',
          },
        ],
      }),
    );
    await fireEvent.click(await screen.findByRole('button', { name: 'Move to secret file' }));
    expect(screen.getByText('1 change')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Keep in config.toml' })).toBeInTheDocument();

    api.previewConfigChange.mockResolvedValue(configPreview());
    await fireEvent.click(screen.getByRole('button', { name: 'Review changes' }));
    await waitFor(() => expect(api.previewConfigChange).toHaveBeenCalled());
    const sent = api.previewConfigChange.mock.calls[0][0];
    expect(sent.move_to_file).toEqual(['sms.twilio.auth_token']);
    expect(sent.ops).toEqual([]);
    expect(sent.secrets).toEqual({});
  });
});

describe('the raw editor', () => {
  it('locks the form while it holds the file and shows a parse error from the review', async () => {
    mount(configView([imapHost], { raw_toml: 'bot_name = "Filebot"\n' }));
    await fireEvent.click(await screen.findByRole('button', { name: 'Edit as text' }));
    await fireEvent.input(screen.getByLabelText(/^config\.toml/), {
      target: { value: 'bot_name = = "x"\n' },
    });
    expect(screen.getByText('1 change')).toBeInTheDocument();
    // The form shows values only while the whole file is pending.
    expect(screen.queryByLabelText('imap_host', { selector: 'input' })).toBeNull();

    api.previewConfigChange.mockRejectedValue(
      new api.ConfigChangeError('The change cannot be read.', 400, 'invalid_change', {
        errors: ['the TOML does not parse: Invalid value (at line 1, column 12)'],
        problems: [],
      }),
    );
    await fireEvent.click(screen.getByRole('button', { name: 'Review changes' }));
    expect(await screen.findByText(/at line 1, column 12/)).toBeInTheDocument();
    expect(api.previewConfigChange).toHaveBeenCalledWith(
      expect.objectContaining({ ops: [], raw: 'bot_name = = "x"\n' }),
    );
  });

  it('cannot be opened while the form holds changes', async () => {
    mount(configView([imapHost]));
    await fireEvent.input(await screen.findByLabelText('imap_host'), {
      target: { value: 'new' },
    });
    expect(screen.getByRole('button', { name: 'Edit as text' })).toBeDisabled();
  });
});

describe('history', () => {
  it('follows a request that is already open when the page loads', async () => {
    api.getConfigRequest.mockResolvedValue(configRequest({ id: 21, status: 'taken' }));
    mount(configView([imapHost]), [
      configRequest({ id: 21, status: 'taken' }),
      configRequest({ id: 20, status: 'applied' }),
    ]);
    expect(await screen.findByText('Change #21')).toBeInTheDocument();
    await waitFor(() => expect(api.getConfigRequest).toHaveBeenCalledWith(21, expect.any(Number)));
    await fireEvent.input(screen.getByLabelText('imap_host'), {
      target: { value: 'new' },
    });
    expect(screen.getByRole('button', { name: 'Review changes' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Discard' })).toBeEnabled();
  });

  it('restores an applied change through preview', async () => {
    mount(configView([imapHost]), [
      configRequest({ id: 12, status: 'applied', document_toml: 'bot_name = "Old"\n' }),
    ]);
    api.restoreConfigRequest.mockResolvedValue({
      change_set: { base_digest: 'digest-1', ops: [], raw: 'bot_name = "Old"\n', secrets: {} },
      preview: configPreview({
        diff: ['--- config.toml', '+++ config.toml', '-bot_name = "New"', '+bot_name = "Old"'],
        problems: {
          blocking: [],
          warnings: [
            {
              kind: 'warning',
              path: ['email', 'imap_password'],
              message: 'email.imap_password was cleared after this change; it stays cleared',
              blocking: false,
            },
          ],
        },
      }),
      note: 'Restoring brings back the configuration only.',
    });
    await fireEvent.click(await screen.findByRole('button', { name: 'Restore' }));
    expect(api.restoreConfigRequest).toHaveBeenCalledWith(12);
    expect(await screen.findByText(/\+bot_name = "Old"/)).toBeInTheDocument();
    expect(screen.getByText(/was cleared after this change/)).toBeInTheDocument();
    expect(
      screen.getAllByText(/Restoring change #12. Restoring brings back the configuration only./)
        .length,
    ).toBeGreaterThan(0);
    expect(api.previewConfigChange).not.toHaveBeenCalled();

    // Closing the review keeps the restored file as the pending change.
    await fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    expect(screen.getByText('1 change')).toBeInTheDocument();
    expect((screen.getByLabelText(/^config\.toml/) as HTMLTextAreaElement).value).toBe(
      'bot_name = "Old"\n',
    );
    api.previewConfigChange.mockResolvedValue(configPreview());
    await fireEvent.click(screen.getByRole('button', { name: 'Review changes' }));
    await waitFor(() =>
      expect(api.previewConfigChange).toHaveBeenCalledWith({
        base_digest: 'digest-1',
        ops: [],
        raw: 'bot_name = "Old"\n',
        secrets: {},
      }),
    );
  });
});

const googleFields = [
  configField({
    path: ['google_workspace', 'enabled'],
    value: false,
    default: false,
    type: 'bool',
    editor: 'bool',
  }),
  configField({ path: ['google_workspace', 'client_id'] }),
  configField({
    path: ['google_workspace', 'client_secret'],
    secret: true,
    set: true,
    value: null,
    editor: 'secret',
    credential: { kind: 'file', name: 'istota_google_workspace_client_secret' },
  }),
  configField({
    path: ['google_workspace', 'scopes'],
    type: 'list',
    editor: 'list',
    value: ['https://www.googleapis.com/auth/drive.readonly'],
    default: ['https://www.googleapis.com/auth/drive.readonly'],
  }),
];

describe('filter', () => {
  const overrides = configField({
    path: ['models', 'overrides'],
    value: {},
    editor: 'table',
    toml: '',
    doc: 'Per-model patches. The fields most often set: output_cap, context_window.',
  });
  const imapUser = configField({
    path: ['email', 'imap_user'],
    value: 'istota',
    doc: 'The account that signs in to imap_host.',
  });

  async function filterBy(text: string) {
    mount(configView([imapHost, imapUser, overrides]));
    await fireEvent.input(await screen.findByLabelText('Filter settings'), {
      target: { value: text },
    });
  }

  it('finds a key named only in help text and says where it matched', async () => {
    await filterBy('output_cap');
    expect(screen.getByLabelText(/^overrides/, { selector: 'textarea' })).toBeInTheDocument();
    expect(screen.queryByLabelText('imap_host')).toBeNull();
    expect(screen.getByText('1 matching in help text')).toBeInTheDocument();
  });

  it('leaves help text out when a name matches', async () => {
    await filterBy('imap_host');
    expect(screen.getByLabelText('imap_host')).toBeInTheDocument();
    expect(screen.queryByLabelText('imap_user')).toBeNull();
    expect(screen.getByText('1 matching')).toBeInTheDocument();
  });

  it('says so when neither names nor help text match', async () => {
    await filterBy('no_such_setting');
    expect(screen.getByText(/No settings match/)).toBeInTheDocument();
  });
});

// ISSUE-1535: WebKit skips a card that goes back to `auto` on blur. jsdom does no layout,
// so this reads which of the page's rules apply to a card, not what is drawn.
describe('drawing of the section cards', () => {
  const css = readFileSync(join(__dirname, '+page.svelte'), 'utf8').split('<style>')[1];
  const rules = [...css.matchAll(/([^{}]+)\{[^{}]*content-visibility:\s*(\w+);[^{}]*\}/g)].map(
    ([, selector, value]) => ({
      selector: selector
        .replace(/\/\*[\s\S]*?\*\//g, '')
        .replace(/:global\((.*)\)/, '$1')
        .trim(),
      value,
    }),
  );

  /** `auto` on a card the browser may skip while it is off screen. */
  function drawing(title: string): string | undefined {
    const card = screen.getByRole('heading', { name: title }).closest('.config-section')!;
    // jsdom matches no `:focus-within`, which the rules before ISSUE-1535 used.
    const within = card.contains(document.activeElement) ? '' : ':not(*)';
    return rules
      .filter((rule) => card.matches(rule.selector.replace(':focus-within', within)))
      .at(-1)?.value;
  }

  const smsProvider = configField({ path: ['sms', 'provider'], value: 'twilio', in_file: true });

  it.each(['', '?section=email'])(
    'keeps a card drawn after focus leaves it, at %s',
    async (query) => {
      page.url = new URL(`http://localhost/istota/admin/config${query}`);
      mount(configView([imapHost, smsProvider]));
      const field = await screen.findByRole('textbox', { name: 'imap_host' });
      expect(drawing('[email]')).toBe('auto');

      field.focus();
      await tick();
      expect(drawing('[email]')).toBe('visible');

      field.blur();
      await tick();
      expect(drawing('[email]')).toBe('visible');
    },
  );

  it('leaves the cards nobody has used to be skipped, and remembers the used one', async () => {
    mount(configView([imapHost, smsProvider]));
    (await screen.findByRole('textbox', { name: 'imap_host' })).focus();
    const filter = screen.getByLabelText('Filter settings');
    filter.focus();
    await tick();
    expect(drawing('[email]')).toBe('visible');
    expect(drawing('[sms]')).toBe('auto');

    await fireEvent.input(filter, { target: { value: 'sms' } });
    expect(screen.queryByRole('heading', { name: '[email]' })).toBeNull();
    await fireEvent.input(filter, { target: { value: '' } });
    expect(drawing('[email]')).toBe('visible');
    expect(drawing('[sms]')).toBe('auto');
  });
});

describe('section navigation', () => {
  it('opens all Google fields, including defaults absent from the file, and can be cleared', async () => {
    page.url = new URL('http://localhost/istota/admin/config?section=google_workspace');
    mount(configView([imapHost, ...googleFields]));
    expect(await screen.findByLabelText('Filter settings')).toHaveValue('google_workspace');
    expect(screen.queryByLabelText('imap_host', { selector: 'input' })).toBeNull();
    expect(screen.getByLabelText('enabled')).not.toBeChecked();
    expect(screen.getByLabelText('client_id')).toHaveValue('');
    expect(screen.getByLabelText('client_secret')).toHaveValue('');
    expect(screen.getByLabelText('scopes')).toHaveAttribute(
      'placeholder',
      'https://www.googleapis.com/auth/drive.readonly',
    );
    expect(screen.getByRole('button', { name: 'Review changes' })).toBeDisabled();
    await fireEvent.input(screen.getByLabelText('Filter settings'), { target: { value: '' } });
    expect(screen.getByLabelText('imap_host')).toBeInTheDocument();
    expect(screen.getByLabelText('client_id')).toBeInTheDocument();
  });

  it.each(['', '?section=unknown', '?section=google', '?section=Google_workspace'])(
    'leaves the editor unfiltered for %s',
    async (query) => {
      page.url = new URL(`http://localhost/istota/admin/config${query}`);
      mount(configView([imapHost, ...googleFields]));
      expect(await screen.findByLabelText('Filter settings')).toHaveValue('');
      expect(screen.getByLabelText('imap_host')).toBeInTheDocument();
      expect(screen.getByLabelText('client_id')).toBeInTheDocument();
    },
  );

  it('changes sections on a retained page without losing either part of a draft', async () => {
    page.url = new URL('http://localhost/istota/admin/config?section=google_workspace');
    mount(configView([imapHost, ...googleFields]));
    await fireEvent.input(await screen.findByLabelText('client_id'), {
      target: { value: 'replacement-client' },
    });
    await fireEvent.input(screen.getByLabelText('client_secret'), {
      target: { value: 'replacement-secret' },
    });
    page.url = new URL('http://localhost/istota/admin/config?section=email');
    expect(await screen.findByLabelText('imap_host')).toBeInTheDocument();
    expect(screen.queryByLabelText('client_id', { selector: 'input' })).toBeNull();
    page.url = new URL('http://localhost/istota/admin/config?section=google_workspace');
    expect(await screen.findByLabelText('client_id')).toHaveValue('replacement-client');
    expect(screen.getByLabelText('client_secret')).toHaveValue('replacement-secret');

    // An unrelated URL change must not reapply a hint the admin has cleared.
    await fireEvent.input(screen.getByLabelText('Filter settings'), { target: { value: '' } });
    page.url = new URL('http://localhost/istota/admin/config?section=google_workspace&other=1');
    await waitFor(() => expect(screen.getByLabelText('Filter settings')).toHaveValue(''));
    expect(screen.getByLabelText('imap_host')).toBeInTheDocument();
    expect(screen.getByText('2 changes')).toBeInTheDocument();

    page.url = new URL('http://localhost/istota/admin/config?section=email');
    await waitFor(() => expect(screen.getByLabelText('Filter settings')).toHaveValue('email'));
    page.url = new URL('http://localhost/istota/admin/config?section=unknown');
    await waitFor(() => expect(screen.getByLabelText('Filter settings')).toHaveValue(''));
    page.url = new URL('http://localhost/istota/admin/config?section=google_workspace');
    await waitFor(() =>
      expect(screen.getByLabelText('Filter settings')).toHaveValue('google_workspace'),
    );
    page.url = new URL('http://localhost/istota/admin/config');
    await waitFor(() => expect(screen.getByLabelText('Filter settings')).toHaveValue(''));
    expect(api.getAdminConfig).toHaveBeenCalledTimes(1);
  });

  it('keeps the edited filter when a review conflict reloads configuration', async () => {
    page.url = new URL('http://localhost/istota/admin/config?section=google_workspace');
    mount(configView([imapHost, ...googleFields]));
    await fireEvent.input(await screen.findByLabelText('client_id'), {
      target: { value: 'replacement-client' },
    });
    await fireEvent.input(screen.getByLabelText('Filter settings'), {
      target: { value: 'client' },
    });
    api.previewConfigChange.mockRejectedValue(
      new api.ConfigChangeError('changed', 409, 'config_changed', { digest: 'digest-2' }),
    );
    api.getAdminConfig.mockResolvedValue(
      configView([imapHost, ...googleFields], { document_digest: 'digest-2' }),
    );
    await fireEvent.click(screen.getByRole('button', { name: 'Review changes' }));
    await screen.findByText(/your changes are kept/);
    expect(screen.getByLabelText('Filter settings')).toHaveValue('client');
    expect(screen.getByLabelText('client_id')).toHaveValue('replacement-client');
  });
});

describe('Google configuration review', () => {
  beforeEach(() => {
    page.url = new URL('http://localhost/istota/admin/config?section=google_workspace');
  });

  it('reviews the client ID and replacement secret together without submitting them', async () => {
    mount(configView([imapHost, ...googleFields]));
    await fireEvent.input(await screen.findByLabelText('client_id'), {
      target: { value: 'replacement-client' },
    });
    await fireEvent.input(screen.getByLabelText('client_secret'), {
      target: { value: 'replacement-secret' },
    });
    api.previewConfigChange.mockResolvedValue(configPreview());
    await fireEvent.click(screen.getByRole('button', { name: 'Review changes' }));
    await waitFor(() =>
      expect(api.previewConfigChange).toHaveBeenCalledWith({
        base_digest: 'digest-1',
        ops: [{ op: 'set', path: ['google_workspace', 'client_id'], value: 'replacement-client' }],
        raw: null,
        secrets: { istota_google_workspace_client_secret: 'replacement-secret' },
      }),
    );
    expect(api.submitConfigChange).not.toHaveBeenCalled();
  });

  it('leaves an untouched secret unchanged and requires an explicit clear', async () => {
    mount(configView(googleFields));
    await fireEvent.input(await screen.findByLabelText('client_id'), {
      target: { value: 'replacement-client' },
    });
    api.previewConfigChange.mockResolvedValue(configPreview());
    await fireEvent.click(screen.getByRole('button', { name: 'Review changes' }));
    await waitFor(() =>
      expect(api.previewConfigChange).toHaveBeenLastCalledWith(
        expect.objectContaining({ secrets: {} }),
      ),
    );
    await fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    await fireEvent.click(screen.getByRole('button', { name: 'Clear stored client_secret' }));
    expect(screen.getByText('Will be cleared.')).toBeInTheDocument();
    await fireEvent.click(screen.getByRole('button', { name: 'Review changes' }));
    await waitFor(() =>
      expect(api.previewConfigChange).toHaveBeenLastCalledWith(
        expect.objectContaining({ secrets: { istota_google_workspace_client_secret: '' } }),
      ),
    );
  });

  it('keeps Google settings read-only without a host applier', async () => {
    mount(
      configView(googleFields, {
        editable: false,
        applier: { kind: 'none', available: false, reason: 'This install has no config applier.' },
      }),
    );
    await fireEvent.click(await screen.findByText('Read-only: changes are made on the host'));
    expect(screen.getByText('This install has no config applier.')).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: '[google_workspace]' })).toBeInTheDocument();
    expect(screen.queryByLabelText('client_id', { selector: 'input' })).toBeNull();
    expect(screen.queryByLabelText('client_secret', { selector: 'input' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Review changes' })).toBeNull();
  });

  it.each(['environment', 'managed'] as const)(
    'keeps %s Google fields read-only',
    async (source) => {
      const reason = source === 'environment' ? 'Set by the environment.' : 'Managed by ansible.';
      const view = configView(
        googleFields.map((field) => ({ ...field, editor: 'readonly', read_only_reason: reason })),
      );
      if (source === 'managed') {
        view.managed.config = { managed: true, source: 'ansible', at: null };
        view.managed.secrets = { managed: true, source: 'ansible', at: null };
      }
      mount(view);
      expect((await screen.findAllByText(reason)).length).toBe(4);
      expect(screen.queryByLabelText('client_id', { selector: 'input' })).toBeNull();
      expect(screen.queryByLabelText('client_secret', { selector: 'input' })).toBeNull();
      expect(screen.queryByRole('button', { name: 'Clear stored client_secret' })).toBeNull();
      expect(screen.getByRole('button', { name: 'Review changes' })).toBeDisabled();
      expect(api.previewConfigChange).not.toHaveBeenCalled();
    },
  );
});

function credentialField(path: string[], set: boolean) {
  return configField({
    path,
    secret: true,
    set,
    value: null,
    editor: 'secret',
    credential: { kind: 'file', name: `istota_${path.join('_')}` },
  });
}

function fileSecret(path: string[], overrides: Partial<ConfigSecretFile> = {}): ConfigSecretFile {
  return configSecret({
    name: `istota_${path.join('_')}`,
    label: path.join('.'),
    config_key: path.join('.'),
    ...overrides,
  });
}

function moveProblem(path: string[]): ConfigProblem {
  return {
    kind: 'warning',
    path,
    message: `${path.join('.')} is stored in config.toml in plain text`,
    blocking: false,
    action: 'move',
  };
}

const imapPath = ['email', 'imap_password'];
const smtpPath = ['email', 'smtp_password'];
const twilioPath = ['sms', 'twilio', 'auth_token'];
const nativePath = ['brain', 'native', 'api_key'];

function fieldRow(label: string): HTMLElement {
  return screen.getByText(label).closest('.config-field') as HTMLElement;
}

describe('credential status', () => {
  it('badges each credential field with where its value is held', async () => {
    mount(
      configView(
        [
          credentialField(imapPath, true),
          credentialField(smtpPath, false),
          credentialField(twilioPath, true),
          credentialField(nativePath, true),
        ],
        {
          secrets: [
            fileSecret(imapPath, { set: true, source: 'file' }),
            fileSecret(smtpPath),
            fileSecret(twilioPath, { set: true, source: 'inline' }),
            fileSecret(nativePath, { set: true, source: 'environment' }),
            configSecret({
              name: 'anthropic_api_key',
              label: 'Anthropic API key',
              config_key: null,
              set: true,
              source: 'file',
            }),
          ],
        },
      ),
    );
    await screen.findByLabelText('imap_password');
    expect(within(fieldRow('imap_password')).getByText('Set')).toBeInTheDocument();
    expect(within(fieldRow('smtp_password')).getByText('Not set')).toBeInTheDocument();
    expect(within(fieldRow('auth_token')).getByText('In config.toml')).toBeInTheDocument();
    expect(within(fieldRow('api_key')).getByText('Set outside the stack')).toBeInTheDocument();
    const standalone = screen.getByText('anthropic_api_key').closest('.standalone-field');
    expect(within(standalone as HTMLElement).getByText('Set')).toBeInTheDocument();
  });

  it('keeps the badge on a read-only page, with no input', async () => {
    mount(
      configView([credentialField(twilioPath, true)], {
        editable: false,
        applier: { kind: 'none', available: false, reason: 'No applier.' },
        secrets: [fileSecret(twilioPath, { set: true, source: 'inline' })],
      }),
    );
    expect(await screen.findByText('In config.toml')).toBeInTheDocument();
    expect(screen.queryByLabelText('auth_token', { selector: 'input' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Move all to secret files' })).toBeNull();
  });
});

describe('credentials held in config.toml', () => {
  const inlineView = (overrides: Partial<AdminConfigView> = {}) =>
    configView([imapHost, credentialField(twilioPath, true), credentialField(smtpPath, true)], {
      secrets: [
        fileSecret(twilioPath, { set: true, source: 'inline' }),
        fileSecret(smtpPath, { set: true, source: 'inline' }),
        fileSecret(imapPath, { set: true, source: 'file' }),
      ],
      problems: [moveProblem(twilioPath), moveProblem(smtpPath)],
      ...overrides,
    });

  it('counts them and moves them all by label, with nothing under secrets', async () => {
    mount(inlineView());
    expect(
      await screen.findByText('2 credentials are stored in config.toml in plain text'),
    ).toBeInTheDocument();
    await fireEvent.click(screen.getByRole('button', { name: 'Move all to secret files' }));
    expect(screen.getByText('2 changes')).toBeInTheDocument();
    expect(screen.getAllByRole('button', { name: 'Keep in config.toml' })).toHaveLength(2);

    api.previewConfigChange.mockResolvedValue(configPreview());
    await fireEvent.click(screen.getByRole('button', { name: 'Review changes' }));
    await waitFor(() => expect(api.previewConfigChange).toHaveBeenCalled());
    const sent = api.previewConfigChange.mock.calls[0][0];
    expect(sent.move_to_file).toEqual(['sms.twilio.auth_token', 'email.smtp_password']);
    expect(sent.secrets).toEqual({});
    expect(sent.ops).toEqual([]);
  });

  it('takes the moves back with Keep all', async () => {
    mount(inlineView());
    await fireEvent.click(await screen.findByRole('button', { name: 'Move all to secret files' }));
    await fireEvent.click(screen.getByRole('button', { name: 'Keep all in config.toml' }));
    expect(screen.getByRole('button', { name: 'Move all to secret files' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Review changes' })).toBeDisabled();
  });

  it('shows no notice when every credential is in its file', async () => {
    mount(
      configView([imapHost], { secrets: [fileSecret(imapPath, { set: true, source: 'file' })] }),
    );
    await screen.findByLabelText('imap_host');
    expect(screen.queryByText(/stored in config.toml in plain text/)).toBeNull();
  });

  it('says why none can move when a plan manages the credentials', async () => {
    const view = inlineView({
      secrets: [
        fileSecret(twilioPath, { set: true, source: 'inline', movable: false }),
        fileSecret(smtpPath, { set: true, source: 'inline', movable: false }),
      ],
      problems: [],
    });
    view.managed.secrets = { managed: true, source: 'ansible', at: null };
    mount(view);
    expect(
      await screen.findByText(
        /None of them can be moved from here, because a plan \(ansible\) manages the deployment credentials/,
      ),
    ).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Move all to secret files' })).toBeNull();
  });

  it('keeps the moves that still apply when the file changed underneath', async () => {
    mount(inlineView());
    await fireEvent.click(await screen.findByRole('button', { name: 'Move all to secret files' }));
    api.previewConfigChange.mockRejectedValue(
      new api.ConfigChangeError('changed', 409, 'config_changed', { digest: 'digest-2' }),
    );
    // The Twilio token was moved by someone else meanwhile.
    api.getAdminConfig.mockResolvedValue(
      inlineView({
        document_digest: 'digest-2',
        secrets: [
          fileSecret(twilioPath, { set: true, source: 'file' }),
          fileSecret(smtpPath, { set: true, source: 'inline' }),
        ],
        problems: [moveProblem(smtpPath)],
      }),
    );
    await fireEvent.click(screen.getByRole('button', { name: 'Review changes' }));
    expect(await screen.findByText(/1 of your changes no longer apply/)).toBeInTheDocument();
    expect(screen.getByText('1 change')).toBeInTheDocument();

    api.previewConfigChange.mockResolvedValue(configPreview({ base_digest: 'digest-2' }));
    await fireEvent.click(screen.getByRole('button', { name: 'Review changes' }));
    await waitFor(() =>
      expect(api.previewConfigChange).toHaveBeenLastCalledWith({
        base_digest: 'digest-2',
        ops: [],
        raw: null,
        secrets: {},
        move_to_file: ['email.smtp_password'],
      }),
    );
  });
});

describe('the [servarr] apps editor', () => {
  const RADARR_FILE = 'istota_servarr_radarr_api_key';

  function servarrConnection(over: Partial<AdminServarrConnection> = {}): AdminServarrConnection {
    return {
      id: 'servarr',
      label: 'Servarr',
      status: 'configured',
      apps: [
        {
          app: 'radarr',
          url: 'http://10.0.0.5:7878',
          api_key_set: true,
          incomplete: false,
          problem: null,
          check: null,
        },
      ],
      missing: ['sonarr', 'lidarr', 'prowlarr'],
      requesters: [],
      defaults: {},
      ...over,
    };
  }

  const NO_APPS: Partial<AdminServarrConnection> = {
    status: 'disabled',
    apps: [],
    missing: ['sonarr', 'radarr', 'lidarr', 'prowlarr'],
  };

  function keyFiles(readOnlyReason: string | null = null): ConfigSecretFile[] {
    return ['sonarr', 'radarr', 'lidarr', 'prowlarr'].map((name) =>
      configSecret({
        name: `istota_servarr_${name}_api_key`,
        label: `servarr.apps.${name}.api_key`,
        config_key: `servarr.apps.${name}.api_key`,
        section: 'servarr',
        set: name === 'radarr',
        source: name === 'radarr' ? 'file' : 'none',
        read_only_reason: readOnlyReason,
      }),
    );
  }

  function servarrFields(
    appsOver: Partial<AdminConfigField> = {},
    grants: Record<string, string[]> = { '10.0.0.5': ['servarr'] },
  ) {
    return [
      configField({
        path: ['private_hosts'],
        type: 'dict',
        editor: 'table',
        value: grants,
        default: {},
        in_file: true,
        toml: '[private_hosts]\n"10.0.0.5" = ["servarr"]\n',
      }),
      configField({
        path: ['servarr', 'apps'],
        type: 'dict',
        editor: 'table',
        value: { radarr: null },
        in_file: true,
        ...appsOver,
      }),
    ];
  }

  function mountServarr(
    over: Partial<AdminServarrConnection> = {},
    viewOver: Partial<AdminConfigView> = {},
    appsOver: Partial<AdminConfigField> = {},
  ) {
    api.getAdminConnections.mockResolvedValue({ connections: [servarrConnection(over)] });
    mount(configView([imapHost, ...servarrFields(appsOver)], { secrets: keyFiles(), ...viewOver }));
  }

  async function block(app: string) {
    return within(await screen.findByTestId(`servarr-app-${app}`));
  }

  async function review() {
    api.previewConfigChange.mockResolvedValue(configPreview());
    await fireEvent.click(screen.getByRole('button', { name: 'Review changes' }));
    await waitFor(() => expect(api.previewConfigChange).toHaveBeenCalled());
    return api.previewConfigChange.mock.calls.at(-1)?.[0];
  }

  it('shows a block per app with its URL and key status, and no pointer to Connections', async () => {
    mountServarr();
    const radarr = await block('radarr');
    expect(radarr.getByLabelText<HTMLInputElement>(/^URL/).value).toBe('http://10.0.0.5:7878');
    expect(radarr.getByLabelText<HTMLInputElement>(/^API key/).value).toBe('');
    expect(radarr.getByText('Set')).toBeInTheDocument();
    expect((await block('sonarr')).getByText('Not connected.')).toBeInTheDocument();
    expect(screen.queryByText(/card in Connections has a form/)).toBeNull();
    expect(screen.queryByRole('link', { name: 'Open Connections' })).toBeNull();
  });

  it('leaves the keys to the app blocks, and draws them itself only without the blocks', async () => {
    mountServarr();
    await block('radarr');
    expect(screen.queryByText(RADARR_FILE)).toBeNull();
    cleanup();

    api.getAdminConnections.mockRejectedValue(new Error('down'));
    mount(configView([imapHost, ...servarrFields()], { secrets: keyFiles() }));
    expect(await screen.findByLabelText(new RegExp(`^${RADARR_FILE}`))).toBeInTheDocument();
  });

  it('sends a changed URL as an op and a new key under its file name', async () => {
    mountServarr();
    const radarr = await block('radarr');
    await fireEvent.input(radarr.getByLabelText(/^URL/), {
      target: { value: 'http://10.0.0.5:7879' },
    });
    await fireEvent.input(radarr.getByLabelText(/^API key/), {
      target: { value: 'fixture-arr-key-9' },
    });
    expect(screen.getByText('2 changes')).toBeInTheDocument();
    const sent = await review();
    expect(sent.ops).toEqual([
      { op: 'set', path: ['servarr', 'apps', 'radarr', 'url'], value: 'http://10.0.0.5:7879' },
    ]);
    expect(sent.secrets).toEqual({ [RADARR_FILE]: 'fixture-arr-key-9' });
  });

  it('removes the table of an app turned off and clears its key file', async () => {
    mountServarr();
    await fireEvent.click((await block('radarr')).getByLabelText('Connected'));
    const sent = await review();
    expect(sent.ops).toEqual([{ op: 'unset', path: ['servarr', 'apps', 'radarr'] }]);
    expect(sent.secrets).toEqual({ [RADARR_FILE]: '' });
  });

  it('adds a first app on an install with none (ISSUE-767)', async () => {
    mountServarr(NO_APPS);
    const sonarr = await block('sonarr');
    await fireEvent.click(sonarr.getByLabelText('Connected'));
    const url = sonarr.getByLabelText<HTMLInputElement>(/^URL/);
    expect(url.placeholder).toBe('http://192.168.1.10:8989');
    await fireEvent.input(url, { target: { value: 'https://sonarr.example.com' } });
    await fireEvent.input(sonarr.getByLabelText(/^API key/), {
      target: { value: 'fixture-arr-key-1' },
    });
    const sent = await review();
    expect(sent.ops).toEqual([
      {
        op: 'set',
        path: ['servarr', 'apps', 'sonarr', 'url'],
        value: 'https://sonarr.example.com',
      },
    ]);
    expect(sent.secrets).toEqual({ istota_servarr_sonarr_api_key: 'fixture-arr-key-1' });
  });

  it('refuses plain HTTP to a host with no grant before any preview, and says what to write', async () => {
    mountServarr();
    const radarr = await block('radarr');
    await fireEvent.input(radarr.getByLabelText(/^URL/), {
      target: { value: 'http://10.0.0.9:7878' },
    });
    await fireEvent.click(screen.getByRole('button', { name: 'Review changes' }));
    expect(api.previewConfigChange).not.toHaveBeenCalled();
    expect(radarr.getAllByText(/Under General/)[0].textContent).toContain(
      'add "10.0.0.9" = ["servarr"] below [private_hosts]',
    );
    expect(radarr.queryByRole('button', { name: /private hosts/ })).toBeNull();
  });

  it('takes a host the table grants to servarr, and not one it grants to another consumer', async () => {
    api.getAdminConnections.mockResolvedValue({ connections: [servarrConnection()] });
    const grants = { '10.0.0.9': ['servarr'], '10.0.0.7': ['browser'] };
    mount(configView([imapHost, ...servarrFields({}, grants)], { secrets: keyFiles() }));
    const radarr = await block('radarr');
    await fireEvent.input(radarr.getByLabelText(/^URL/), {
      target: { value: 'http://10.0.0.7:7878' },
    });
    await fireEvent.click(screen.getByRole('button', { name: 'Review changes' }));
    expect(api.previewConfigChange).not.toHaveBeenCalled();

    await fireEvent.input(radarr.getByLabelText(/^URL/), {
      target: { value: 'http://10.0.0.9:7878' },
    });
    const sent = await review();
    expect(sent.ops).toEqual([
      { op: 'set', path: ['servarr', 'apps', 'radarr', 'url'], value: 'http://10.0.0.9:7878' },
    ]);
  });

  it('does not refuse an app while the table has a pending edit it cannot read', async () => {
    mountServarr();
    const radarr = await block('radarr');
    await fireEvent.input(radarr.getByLabelText(/^URL/), {
      target: { value: 'http://10.0.0.9:7878' },
    });
    const toml = '[private_hosts]\n"10.0.0.9" = ["servarr"]\n';
    await fireEvent.input(screen.getByLabelText(/^private_hosts/), { target: { value: toml } });
    expect(radarr.queryByText(/Under General/)).toBeNull();
    const sent = await review();
    expect(sent.ops).toContainEqual({ op: 'set_toml', path: ['private_hosts'], toml });
  });

  it('shows a read-only key with its reason and no input', async () => {
    const reason = 'Managed by ansible. Change it there.';
    mountServarr({}, { secrets: keyFiles(reason) });
    const radarr = await block('radarr');
    expect(radarr.getByText(reason)).toBeInTheDocument();
    expect(radarr.getByText('Set')).toBeInTheDocument();
    expect(radarr.queryByLabelText(/^API key/, { selector: 'input' })).toBeNull();
  });

  it('is read-only with the reason when a plan manages config.toml', async () => {
    const reason = 'config.toml is managed by ansible.';
    mountServarr({}, {}, { editor: 'readonly', read_only_reason: reason });
    const radarr = await block('radarr');
    expect(radarr.getByText('http://10.0.0.5:7878')).toBeInTheDocument();
    expect(radarr.queryByLabelText(/^URL/, { selector: 'input' })).toBeNull();
    expect(radarr.queryByLabelText('Connected', { selector: 'input' })).toBeNull();
    expect(screen.getAllByText(reason).length).toBeGreaterThan(0);
  });

  it('keeps the app edits when config.toml changed underneath', async () => {
    mountServarr();
    const radarr = await block('radarr');
    await fireEvent.input(radarr.getByLabelText(/^URL/), {
      target: { value: 'http://10.0.0.5:7879' },
    });
    api.previewConfigChange.mockRejectedValueOnce(
      new api.ConfigChangeError('changed', 409, 'config_changed', { digest: 'digest-2' }),
    );
    api.getAdminConfig.mockResolvedValue(
      configView([imapHost, ...servarrFields()], {
        secrets: keyFiles(),
        document_digest: 'digest-2',
      }),
    );
    await fireEvent.click(screen.getByRole('button', { name: 'Review changes' }));
    expect(await screen.findByText(/your changes are kept/)).toBeInTheDocument();
    expect((await block('radarr')).getByLabelText<HTMLInputElement>(/^URL/).value).toBe(
      'http://10.0.0.5:7879',
    );
    const sent = await review();
    expect(sent).toMatchObject({
      base_digest: 'digest-2',
      ops: [
        { op: 'set', path: ['servarr', 'apps', 'radarr', 'url'], value: 'http://10.0.0.5:7879' },
      ],
    });
  });

  it('discards the app edits with the rest of the change', async () => {
    mountServarr();
    const radarr = await block('radarr');
    await fireEvent.input(radarr.getByLabelText(/^URL/), {
      target: { value: 'http://10.0.0.5:7879' },
    });
    await fireEvent.click(screen.getByRole('button', { name: 'Discard' }));
    expect(radarr.getByLabelText<HTMLInputElement>(/^URL/).value).toBe('http://10.0.0.5:7878');
    expect(screen.getByRole('button', { name: 'Review changes' })).toBeDisabled();
  });
});

/** The ops the page sends to preview when Review changes is pressed. */
async function reviewedOps() {
  api.previewConfigChange.mockResolvedValue(configPreview());
  await fireEvent.click(screen.getByRole('button', { name: 'Review changes' }));
  await waitFor(() => expect(api.previewConfigChange).toHaveBeenCalled());
  return api.previewConfigChange.mock.calls[0][0].ops;
}

describe('model fields', () => {
  /** Pick an option out of a `Select` the way bits-ui listens for it: the
   *  item commits on pointerup, so a plain click selects nothing. */
  async function openSelect(ariaLabel: string) {
    const trigger = screen.getByRole('button', { name: selectName(ariaLabel) });
    await fireEvent.pointerDown(trigger, { pointerType: 'mouse', button: 0 });
    await fireEvent.pointerUp(trigger, { pointerType: 'mouse', button: 0 });
    await fireEvent.click(trigger);
  }

  async function pick(ariaLabel: string, optionLabel: string) {
    await openSelect(ariaLabel);
    const item = screen.getByText(optionLabel).closest('[data-select-item]');
    if (!item) throw new Error(`no option ${optionLabel} under ${ariaLabel}`);
    await fireEvent.pointerMove(item, { pointerType: 'mouse' });
    await fireEvent.pointerDown(item, { pointerType: 'mouse', button: 0 });
    await fireEvent.pointerUp(item, { pointerType: 'mouse', button: 0 });
  }

  async function selectOptions(ariaLabel: string): Promise<string[]> {
    await openSelect(ariaLabel);
    return [...document.querySelectorAll('[data-select-item]')].map((el) =>
      (el.textContent ?? '').trim(),
    );
  }

  async function chooseModel(ariaLabel: string, label: string) {
    await fireEvent.focus(screen.getByRole('combobox', { name: ariaLabel }));
    await fireEvent.mouseDown(screen.getByRole('option', { name: label }));
  }

  const native = configModelField(['brain', 'native', 'model'], 'openrouter/z-ai/glm-5.3-flash', {
    sources: ['openrouter', 'anthropic'],
  });

  it('fills the model list from the chosen source', async () => {
    mount(configView([native], { model_catalogue: configCatalogue() }));
    await screen.findByRole('combobox', { name: 'model model' });
    await pick('model source', 'Anthropic');
    await fireEvent.focus(screen.getByRole('combobox', { name: 'model model' }));
    expect(
      screen.getByRole('option', {
        name: 'anthropic/claude-sonnet-5-5 · enabled',
      }),
    ).toBeInTheDocument();
    expect(screen.queryByRole('option', { name: /kimi/ })).toBeNull();
  });

  it('offers the effort levels the chosen model takes', async () => {
    mount(configView([native], { model_catalogue: configCatalogue() }));
    await screen.findByRole('combobox', { name: 'model model' });
    expect(await selectOptions('model effort')).toEqual(['Default effort']);
    cleanup();
    const kimi = configModelField(['brain', 'native', 'model'], 'openrouter/moonshotai/kimi-k2.6', {
      sources: ['openrouter', 'anthropic'],
    });
    mount(configView([kimi], { model_catalogue: configCatalogue() }));
    await screen.findByRole('combobox', { name: 'model model' });
    expect(await selectOptions('model effort')).toEqual([
      'Default effort',
      'low',
      'medium',
      'high',
    ]);
  });

  it('keeps a stored value outside the catalogue through a save of another field', async () => {
    const claude = configModelField(['brain', 'claude_code', 'model'], 'claude-legacy-20240101');
    mount(configView([claude, imapHost], { model_catalogue: configCatalogue() }));
    expect(
      await screen.findByText('Not in the catalogue: claude-legacy-20240101'),
    ).toBeInTheDocument();
    await fireEvent.input(screen.getByLabelText('imap_host'), { target: { value: 'new' } });
    expect(await reviewedOps()).toEqual([
      { op: 'set', path: ['email', 'imap_host'], value: 'new' },
    ]);
  });

  it('saves an id typed under Other… as a ref under the provider', async () => {
    mount(configView([native], { model_catalogue: configCatalogue() }));
    await screen.findByRole('combobox', { name: 'model model' });
    await chooseModel('model model', 'Other…');
    await fireEvent.input(screen.getByLabelText('model model id'), {
      target: { value: 'new-vendor/new-model' },
    });
    expect(screen.getByText(/catalogue does not list openrouter\/new-vendor/)).toBeInTheDocument();
    expect(await reviewedOps()).toEqual([
      {
        op: 'set',
        path: ['brain', 'native', 'model'],
        value: 'openrouter/new-vendor/new-model',
      },
    ]);
  });

  it('shows each enabled entry’s match count', async () => {
    const enabled = configField({
      path: ['models', 'enabled'],
      value: ['anthropic/*'],
      default: null,
      in_file: true,
      editor: 'model_patterns',
      type: 'list',
    });
    mount(
      configView([enabled], {
        model_catalogue: configCatalogue({ pattern_counts: { 'anthropic/*': 7 } }),
      }),
    );
    expect(await screen.findByText('7 models')).toBeInTheDocument();
    await fireEvent.click(screen.getByRole('button', { name: 'Add pattern' }));
    await fireEvent.input(screen.getByLabelText('enabled entry 2'), {
      target: { value: 'openrouter/*' },
    });
    expect(screen.getByText('2 models')).toBeInTheDocument();
    expect(await reviewedOps()).toEqual([
      { op: 'set', path: ['models', 'enabled'], value: ['anthropic/*', 'openrouter/*'] },
    ]);
  });

  it('falls back to a text field with no catalogue', async () => {
    mount(configView([native], { model_catalogue: null }));
    expect(await screen.findByLabelText('model')).toHaveValue('openrouter/z-ai/glm-5.3-flash');
    expect(screen.queryByRole('combobox', { name: 'model model' })).toBeNull();
  });
});

describe('the [models.aliases] editor', () => {
  const aliases = configField({
    path: ['models', 'aliases'],
    value: { fast: 'haiku' },
    default: {},
    in_file: true,
    editor: 'table',
    type: 'dict',
    toml: '[aliases]\nfast = "haiku"\n',
  });

  it('has a row per tier and writes the table back as one set_toml op', async () => {
    mount(configView([aliases], { model_catalogue: configCatalogue() }));
    const general = within(await screen.findByTestId('alias-general'));
    expect(screen.getByTestId('alias-fast')).toBeInTheDocument();
    expect(screen.getByTestId('alias-smart')).toBeInTheDocument();
    await fireEvent.focus(general.getByRole('combobox', { name: 'Claude Code model' }));
    await fireEvent.mouseDown(
      screen.getByRole('option', {
        name: 'anthropic/claude-sonnet-5-5 · enabled',
      }),
    );
    expect(await reviewedOps()).toEqual([
      {
        op: 'set_toml',
        path: ['models', 'aliases'],
        toml: '[aliases]\nfast = "haiku"\ngeneral = { anthropic = "anthropic/claude-sonnet-5-5" }\n',
      },
    ]);
  });
});

describe('backup', () => {
  function stubDownloads() {
    const names: string[] = [];
    const blobs: Blob[] = [];
    let blob: Blob | null = null;
    // jsdom has no object URLs.
    vi.stubGlobal(
      'URL',
      Object.assign(URL, {
        createObjectURL: vi.fn((b: Blob) => {
          blob = b;
          return 'blob:fixture';
        }),
        revokeObjectURL: vi.fn(),
      }),
    );
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (
      this: HTMLAnchorElement,
    ) {
      names.push(this.download);
      blobs.push(blob!);
    });
    return { names, blobs };
  }

  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it('downloads the saved file, not the edits the page holds', async () => {
    const downloads = stubDownloads();
    const saved = configView([imapHost], { raw_toml: '[email]\nimap_host = "old"\n' });
    mount(saved);
    await fireEvent.input(await screen.findByLabelText('imap_host'), {
      target: { value: 'new' },
    });
    api.getAdminConfig.mockResolvedValue(
      configView([imapHost], { raw_toml: '[email]\nimap_host = "saved-since"\n' }),
    );
    await fireEvent.click(screen.getByRole('button', { name: 'Back up configuration' }));
    expect(await screen.findByText(/Unsaved changes are not included/)).toBeInTheDocument();
    await fireEvent.click(screen.getByRole('button', { name: 'Download' }));
    await waitFor(() => expect(downloads.names).toHaveLength(1));
    expect(downloads.names[0]).toMatch(/\.toml$/);
    const text = await downloads.blobs[0].text();
    expect(text).toContain('imap_host = "saved-since"');
    expect(text).not.toContain('"new"');
    expect(text.startsWith(saved.backup_limits!.config_preamble)).toBe(true);
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(screen.getByText('1 change')).toBeInTheDocument();
  });

  it('is offered on a read-only installation, and refuses secrets while a change is open', async () => {
    api.getConfigRequest.mockResolvedValue(configRequest({ id: 21, status: 'taken' }));
    mount(
      configView([imapHost], {
        editable: false,
        applier: { kind: 'none', available: false, reason: 'No applier.' },
      }),
      [configRequest({ id: 21, status: 'taken' })],
    );
    await screen.findByText('Change #21');
    await fireEvent.click(screen.getByRole('button', { name: 'Back up configuration' }));
    const box = screen.getByLabelText('Include installation secrets', {
      exact: false,
      selector: 'input',
    });
    expect(box).toBeDisabled();
    expect(screen.getByText(/waiting for the host/)).toBeInTheDocument();
    expect(screen.queryByText(/Unsaved changes/)).toBeNull();
  });

  it('withholds the plain download when the view carries no limit', async () => {
    mount(configView([imapHost], { backup_limits: null }));
    await fireEvent.click(await screen.findByRole('button', { name: 'Back up configuration' }));
    expect(screen.getByRole('button', { name: 'Download' })).toBeDisabled();
  });
});

describe('restore from a file', () => {
  const plain = '[email]\nimap_host = "restored"\n';
  const restorePreview = (preview = configPreview()) => ({
    preview,
    input_digest: 'input-1',
    preview_digest: 'preview-1',
    credentials: [],
    note: 'A plain backup restores the configuration only.',
  });

  async function previewPlain() {
    await fireEvent.click(await screen.findByRole('button', { name: 'Restore configuration' }));
    await fireEvent.change(screen.getByLabelText('Backup file', { selector: 'input' }), {
      target: { files: [new File([plain], 'istota-config.toml')] },
    });
    await fireEvent.click(await screen.findByRole('button', { name: 'Preview' }));
  }

  it('is held back while edits are pending or a change is open', async () => {
    mount(configView([imapHost]));
    const button = await screen.findByRole('button', { name: 'Restore configuration' });
    expect(button).toBeEnabled();
    await fireEvent.input(screen.getByLabelText('imap_host'), { target: { value: 'new' } });
    expect(button).toBeDisabled();
    expect(button).toHaveAttribute('title', expect.stringMatching(/pending changes/));
    cleanup();

    api.getConfigRequest.mockResolvedValue(configRequest({ id: 21, status: 'taken' }));
    mount(configView([imapHost]), [configRequest({ id: 21, status: 'taken' })]);
    await screen.findByText('Change #21');
    expect(screen.getByRole('button', { name: 'Restore configuration' })).toBeDisabled();
  });

  it('reviews an uploaded file and follows the request it creates', async () => {
    api.previewConfigRestore.mockResolvedValue(
      restorePreview(configPreview({ diff: ['+imap_host = "restored"'] })),
    );
    api.submitConfigRestore.mockResolvedValue({ id: 40 });
    api.getConfigRequest.mockResolvedValue(configRequest({ id: 40, status: 'pending' }));
    api.startStepUp.mockResolvedValue({
      request_id: 'step-1',
      method: 'email' as const,
      email_hint: 'a•••@example.com',
      expires_at: 'later',
    });
    mount(configView([imapHost]));
    await previewPlain();
    expect(await screen.findByText(/\+imap_host = "restored"/)).toBeInTheDocument();
    expect(api.previewConfigRestore.mock.calls[0][0]).toMatchObject({
      format: 'toml',
      base_digest: 'digest-1',
    });
    await fireEvent.click(screen.getByRole('button', { name: 'Apply…' }));
    await screen.findByText(/a•••@example.com/);
    await fireEvent.input(screen.getByLabelText('Confirmation code'), {
      target: { value: '123456' },
    });
    await fireEvent.click(screen.getByRole('button', { name: 'Confirm' }));
    expect(await screen.findByText('Change #40')).toBeInTheDocument();
    await waitFor(() => expect(api.getConfigRequest).toHaveBeenCalledWith(40, expect.any(Number)));
    expect(screen.getByRole('button', { name: 'Restore configuration' })).toBeDisabled();
  });

  it('can be inspected on a read-only installation, without Apply', async () => {
    api.previewConfigRestore.mockResolvedValue(restorePreview());
    mount(
      configView([imapHost], {
        editable: false,
        applier: { kind: 'none', available: false, reason: 'No host applier here.' },
      }),
    );
    await previewPlain();
    expect(await screen.findAllByText('No host applier here.')).not.toHaveLength(0);
    expect(screen.getByRole('button', { name: 'Apply…' })).toBeDisabled();
  });
});
