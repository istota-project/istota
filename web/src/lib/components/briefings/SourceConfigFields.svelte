<script lang="ts">
  // Per-kind config fields for a briefing source. Shared by the per-user block
  // editor and the admin shared-block editor so both render identically. Operates
  // on a plain `config` object via an `onChange(patch)` callback. File checks
  // are advisory and never write the draft.
  import { onDestroy } from 'svelte';
  import { checkBriefingPath, getBriefingPathSuggestions, type EmailAccount } from '$lib/api';
  import { debounce } from '@minot/ui/ui/debounce';
  import { latest } from '@minot/ui/ui/latest';
  import { daysAheadLabel, FEEDS_FAILED_MESSAGE } from './settings/briefingSettings';
  import {
    Alert,
    AutocompleteInput,
    Button,
    Input,
    Select,
    type SelectOption,
    Field,
    FormGrid,
    Checkbox,
    Chip,
  } from '@minot/ui';

  interface Props {
    kind: string;
    config: Record<string, unknown>;
    onChange: (patch: Record<string, unknown>) => void;
    browseOptions?: SelectOption[];
    rssOptions?: SelectOption[];
    feedsFailed?: boolean;
    sharedBlockOptions?: SelectOption[];
    userId?: string;
    fileOptions?: string[];
    calendarOptions?: SelectOption[];
    emailAccounts?: EmailAccount[];
    /** What an `email` source reads mail to; undefined says nothing about it. */
    newsletterAddresses?: string[];
    ownerFixed?: boolean;
  }

  let {
    kind,
    config,
    onChange,
    browseOptions = [],
    rssOptions = [],
    feedsFailed = false,
    sharedBlockOptions = [],
    userId = '',
    fileOptions = [],
    calendarOptions = [],
    emailAccounts = [],
    newsletterAddresses,
    ownerFixed = false,
  }: Props = $props();

  const accountValue = $derived((config.account as string) || 'bot');
  // A connected account deleted since the source was saved is no longer
  // listed; the config keeps its id, so it is shown as an unavailable choice
  // until the user picks another one.
  const staleAccount = $derived(
    emailAccounts.length > 0 &&
      accountValue.startsWith('imap:') &&
      !emailAccounts.some((account) => account.id === accountValue),
  );
  // Until the account list loads, the bot address stands in: it is the default
  // the server reads when the config names no account.
  const accountOptions = $derived<SelectOption[]>(
    emailAccounts.length
      ? [
          ...emailAccounts.map((account) => ({
            value: account.id,
            label: account.address ? `${account.label} (${account.address})` : account.label,
            disabled: !account.available,
          })),
          ...(staleAccount
            ? [{ value: accountValue, label: 'Mail account no longer connected', disabled: true }]
            : []),
        ]
      : [{ value: 'bot', label: 'Your bot address' }],
  );
  const selectedAccount = $derived(emailAccounts.find((account) => account.id === accountValue));
  const accountWarning = $derived(
    staleAccount
      ? 'This mail account is no longer connected, so the source reads nothing. Pick another account.'
      : selectedAccount && !selectedAccount.available
        ? selectedAccount.reason
        : undefined,
  );

  let pathSuggestions = $state<string[]>([]);
  let pathStatus = $state<'' | 'checking' | 'ok' | 'missing'>('');
  let pathResolved = $state('');
  const fileKinds = ['todos', 'reminders', 'notes'];
  const filePlaceholder: Record<string, string> = {
    todos: 'shared/team-todo.md',
    reminders: 'istota/config/reminders.md',
    notes: 'istota/notes/agenda.md',
  };

  const pathChecks = latest();
  const checkPath = debounce((path: string, current: () => boolean) => {
    getBriefingPathSuggestions(path)
      .then((response) => {
        if (current()) pathSuggestions = response.paths;
      })
      .catch(() => {});
    if (!path) return;
    pathStatus = 'checking';
    checkBriefingPath(path)
      .then((response) => {
        if (!current()) return;
        pathStatus = response.ok ? 'ok' : 'missing';
        pathResolved = response.resolved ?? '';
      })
      .catch(() => {
        if (current()) pathStatus = '';
      });
  }, 150);

  $effect(() => {
    const fileKind = fileKinds.includes(kind);
    const path = String(config.path ?? '').trim();
    const current = pathChecks.next();
    checkPath.cancel();
    pathStatus = '';
    pathResolved = '';
    if (!fileKind) return;
    checkPath(path, current);
  });
  onDestroy(() => {
    checkPath.cancel();
    pathChecks.dispose();
  });

  const EMAIL_MODE_OPTIONS: SelectOption[] = [
    { value: 'shared', label: 'Shared newsletter pool' },
    { value: 'senders', label: 'Selected senders' },
  ];

  let newSender = $state('');

  function patchNumber(field: string, raw: string) {
    const t = raw.trim();
    if (t === '') {
      onChange({ [field]: undefined });
      return;
    }
    const n = Number(t);
    if (Number.isFinite(n)) onChange({ [field]: n });
  }

  const senders = $derived((config.senders as string[]) ?? []);
  function addSender() {
    const v = newSender.trim();
    if (!v) return;
    if (!senders.includes(v)) onChange({ senders: [...senders, v] });
    newSender = '';
  }
  function removeSender(v: string) {
    onChange({ senders: senders.filter((s) => s !== v) });
  }

  const DAYS_BACK_OPTIONS = [
    { value: '0', label: 'None' },
    { value: '1', label: '1 day' },
    { value: '7', label: '7 days' },
    { value: '30', label: '30 days' },
  ];
  const CALENDAR_FIELDS = [
    { value: 'time', label: 'Time' },
    { value: 'title', label: 'Title' },
    { value: 'description', label: 'Description' },
    { value: 'attendees', label: 'Attendees' },
    { value: 'links', label: 'Links' },
    { value: 'location', label: 'Location' },
  ];
  const calendarFields = $derived((config.fields as string[]) ?? ['time', 'title']);

  const rssValue = $derived.by(() => {
    const ref = config.feed_ref as { kind: string; value: number } | undefined;
    return ref ? `${ref.kind}:${ref.value}` : '';
  });
  const DAYS_AHEAD_OPTIONS: SelectOption[] = [1, 7, 14, 30].map((n) => {
    const label = daysAheadLabel(n);
    return { value: String(n), label: label[0].toUpperCase() + label.slice(1) };
  });
  const browseValue = $derived(config.preset ? `preset:${config.preset}` : '__custom__');
</script>

{#if kind === 'group_memory'}
  <p class="caption">This group's notebook, selected explicitly for the common edition.</p>
{:else if kind === 'group_file'}
  <Field label="Group file path" hint="One text or Markdown file relative to this group's folder."
    ><Input
      value={String(config.path ?? '')}
      oninput={(e) => onChange({ path: e.currentTarget.value })}
    /></Field
  >
{:else if kind === 'personal_file' || kind === 'personal_calendar'}
  {#if !ownerFixed}
    <Field
      label="Source owner"
      hint="A current member's user id. Only that member can select and approve their own resource."
      ><Input
        value={String(config.owner_id ?? userId)}
        oninput={(e) =>
          onChange({
            owner_id: e.currentTarget.value,
            path: undefined,
            calendar_url: undefined,
            fields: undefined,
            lookback_days: undefined,
            lookahead_days: undefined,
            include_private: undefined,
          })}
      /></Field
    >
  {/if}
  {#if config.owner_id === userId}
    {#if kind === 'personal_file'}
      <Field
        label="Personal file"
        hint="One exact text or Markdown file relative to your folder. Its full contents may be summarized or quoted."
        ><AutocompleteInput
          value={String(config.path ?? '')}
          options={fileOptions}
          onValueChange={(v) => onChange({ path: v })}
          ariaLabel="Personal file"
        /></Field
      >
    {:else}
      <Field label="Personal calendar"
        ><Select
          value={String(config.calendar_url ?? '')}
          options={calendarOptions}
          placeholder="Select your calendar"
          onValueChange={(v) =>
            onChange({
              calendar_url: v,
              fields: config.fields ?? ['time', 'title'],
              include_private: config.include_private ?? false,
              lookback_days: config.lookback_days ?? 0,
              lookahead_days: config.lookahead_days ?? 1,
            })}
          ariaLabel="Personal calendar"
          fullWidth
        /></Field
      >
      <div class="field-group" role="group" aria-label="What is shared of each event">
        <span class="description">What is shared of each event</span>
        <div class="field-checks">
          {#each CALENDAR_FIELDS as field (field.value)}
            <Checkbox
              label={field.label}
              checked={calendarFields.includes(field.value)}
              onchange={(on) =>
                onChange({
                  fields: on
                    ? [...calendarFields, field.value]
                    : calendarFields.filter((f) => f !== field.value),
                })}
            />
          {/each}
        </div>
      </div>
      <FormGrid min="10rem">
        <Field label="Days back"
          ><Select
            value={String(config.lookback_days ?? 0)}
            options={DAYS_BACK_OPTIONS}
            onValueChange={(v) => onChange({ lookback_days: Number(v) })}
            ariaLabel="Days back"
            fullWidth
          /></Field
        >
        <Field label="Days ahead"
          ><Select
            value={String(config.lookahead_days ?? 1)}
            options={DAYS_AHEAD_OPTIONS}
            onValueChange={(v) => onChange({ lookahead_days: Number(v) })}
            ariaLabel="Days ahead"
            fullWidth
          /></Field
        >
      </FormGrid>
      <Field
        label="Include private-marked events"
        checkbox
        hint="Excluded by default. Including them requires explicit approval."
        ><Checkbox
          checked={config.include_private === true}
          onchange={(on) => onChange({ include_private: on })}
        /></Field
      >
    {/if}
  {:else}<p class="caption">
      Save this source to ask the member for it. Only they can see and choose their private files
      and calendars.
    </p>{/if}
{:else if fileKinds.includes(kind)}
  <Field
    label="File path"
    hint="Relative to your user folder. Use shared/… for a file shared with the bot, or istota/… for the bot's folder. Required, with no default."
  >
    <AutocompleteInput
      value={String(config.path ?? '')}
      options={pathSuggestions}
      placeholder={filePlaceholder[kind]}
      invalid={pathStatus === 'missing'}
      monospace
      ariaLabel="File path"
      filter={(options) => options}
      onValueChange={(value) => onChange({ path: value || undefined })}
    />
    {#if pathStatus === 'checking'}<p class="caption">Checking…</p>
    {:else if pathStatus === 'ok'}<p class="caption">Resolves to {pathResolved}</p>
    {:else if pathStatus === 'missing'}<p class="caption">
        No file there yet. This source is skipped until the file exists.
      </p>{/if}
  </Field>
{:else if kind === 'email'}
  {#if newsletterAddresses?.length}
    <p class="caption">Reads mail sent to {newsletterAddresses.join(' and ')}.</p>
  {:else if newsletterAddresses}
    <Alert variant="warn">
      This source finds nothing: there is no shared mail address. An admin can set one.
    </Alert>
  {/if}
  <Field label="Mode">
    <Select
      value={(config.mode as string) ?? 'shared'}
      options={EMAIL_MODE_OPTIONS}
      onValueChange={(v) => onChange({ mode: v })}
      ariaLabel="Email mode"
      fullWidth
    />
  </Field>
  {#if config.mode === 'senders'}
    <Field label="Sender filters" hint="An address, or a pattern with *, such as *@example.com.">
      <div class="hstack">
        <Input
          type="text"
          placeholder="*@example.com"
          aria-label="Add a sender pattern"
          bind:value={newSender}
          onkeydown={(e) => {
            if (e.key === 'Enter') {
              e.preventDefault();
              addSender();
            }
          }}
        />
        <Button variant="secondary" onclick={addSender} disabled={!newSender.trim()}>Add</Button>
      </div>
      {#if senders.length}
        <div class="chip-list">
          {#each senders as s (s)}
            <Chip size="xs" removable removeLabel="Remove {s}" onremove={() => removeSender(s)}
              >{s}</Chip
            >
          {/each}
        </div>
      {/if}
    </Field>
  {/if}
  <Field label="Lookback (hours)" hint="Leave blank to use the briefing default.">
    <Input
      type="number"
      min="1"
      value={(config.lookback_hours as number) ?? ''}
      placeholder="Default"
      oninput={(e) => patchNumber('lookback_hours', (e.target as HTMLInputElement).value)}
    />
  </Field>
{:else if kind === 'my_email'}
  <Field label="Account" warning={accountWarning}>
    <Select
      value={accountValue}
      options={accountOptions}
      onValueChange={(v) => onChange({ account: v })}
      ariaLabel="Email account"
      fullWidth
    />
    {#each emailAccounts.filter((account) => !account.available && account !== selectedAccount) as account (account.id)}
      <p class="caption">{account.label}: {account.reason}</p>
    {/each}
  </Field>
  <Field label="Lookback (hours)" hint="Leave blank to read the past 24 hours.">
    <Input
      type="number"
      min="1"
      value={(config.lookback_hours as number) ?? ''}
      placeholder="24"
      oninput={(e) => patchNumber('lookback_hours', (e.target as HTMLInputElement).value)}
    />
  </Field>
{:else if kind === 'rss'}
  <Field label="Feed or category">
    <Select
      value={rssValue}
      options={rssOptions}
      placeholder="Pick a feed / category…"
      onValueChange={(v) => {
        const [k, value] = v.split(':');
        onChange({ feed_ref: { kind: k, value: Number(value) } });
      }}
      ariaLabel="Feed or category"
      fullWidth
    />
  </Field>
  {#if feedsFailed}
    <p class="caption">{FEEDS_FAILED_MESSAGE}</p>
  {:else if rssOptions.length === 0}
    <p class="caption">No feeds yet. Subscribe to one in Feeds first.</p>
  {/if}
  <Field label="Max entries">
    <Input
      type="number"
      min="1"
      value={(config.limit as number) ?? ''}
      placeholder="10"
      oninput={(e) => patchNumber('limit', (e.target as HTMLInputElement).value)}
    />
  </Field>
  <Field label="Unread only" checkbox>
    <Checkbox checked={!!config.unread_only} onchange={(on) => onChange({ unread_only: on })} />
  </Field>
{:else if kind === 'browse'}
  <Field label="Source">
    <Select
      value={browseValue}
      options={browseOptions}
      onValueChange={(v) => {
        if (v === '__custom__') {
          onChange({ preset: undefined, url: (config.url as string) ?? '' });
        } else {
          onChange({ preset: v.split(':')[1], url: undefined });
        }
      }}
      ariaLabel="Browse source"
      fullWidth
    />
  </Field>
  {#if !config.preset}
    <Field label="URL">
      <Input
        type="text"
        placeholder="https://…"
        value={(config.url as string) ?? ''}
        oninput={(e) => onChange({ url: (e.target as HTMLInputElement).value })}
      />
    </Field>
  {/if}
{:else if kind === 'markets'}
  <Field
    label="Indices"
    hint="Symbols separated by commas, such as ^GSPC, ^IXIC. Leave blank for the default set."
  >
    <Input
      type="text"
      value={((config.indices as string[]) ?? []).join(', ')}
      placeholder="Default set"
      oninput={(e) =>
        onChange({
          indices: (e.target as HTMLInputElement).value
            .split(',')
            .map((x) => x.trim())
            .filter(Boolean),
        })}
    />
  </Field>
  <Field label="Futures" hint="Symbols separated by commas. Leave blank for the default set.">
    <Input
      type="text"
      value={((config.futures as string[]) ?? []).join(', ')}
      placeholder="Default set"
      oninput={(e) =>
        onChange({
          futures: (e.target as HTMLInputElement).value
            .split(',')
            .map((x) => x.trim())
            .filter(Boolean),
        })}
    />
  </Field>
{:else if kind === 'calendar'}
  <p class="caption">
    Reads your connected calendars and Istota's own. Calendars added by address are left out.
  </p>
{:else if kind === 'shared_block'}
  <Field label="Shared block" hint="Made once for everyone on this server and added as it is.">
    <Select
      value={(config.name as string) ?? ''}
      options={sharedBlockOptions}
      placeholder="Pick a shared block…"
      onValueChange={(v) => onChange({ name: v })}
      ariaLabel="Shared block"
      fullWidth
    />
  </Field>
  {#if sharedBlockOptions.length === 0}
    <p class="caption">No shared blocks available yet.</p>
  {/if}
  <Field label="Max age (hours)" hint="Older content is left out. Leave blank for no limit.">
    <Input
      type="number"
      min="1"
      value={(config.max_age_hours as number) ?? ''}
      placeholder="No limit"
      oninput={(e) => patchNumber('max_age_hours', (e.target as HTMLInputElement).value)}
    />
  </Field>
{/if}

<style>
  /* Typography is the global .caption; only the <p> reset stays here. */
  p.caption {
    margin: 0.1rem 0;
  }
  .chip-list {
    display: flex;
    flex-wrap: wrap;
    gap: var(--space-1);
    margin-top: var(--space-2);
  }
  /* The label a Field has, over a row of checkboxes that name themselves. */
  .field-group {
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
  }
  .field-checks {
    display: flex;
    flex-wrap: wrap;
    gap: var(--space-2) var(--space-4);
  }
</style>
