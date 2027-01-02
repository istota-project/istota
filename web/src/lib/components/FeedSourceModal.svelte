<script lang="ts">
  import { onMount, untrack } from 'svelte';
  import {
    addFeedAddressSource,
    addFeedFolderSource,
    addFeedSource,
    getGmailLabels,
    updateFeedSource,
    type FeedMailAccount,
    type FeedSource,
    type SourceGrouping,
    type GmailLabel,
  } from '$lib/api';
  import { KIND, type SourceKind } from '$lib/feeds/mailSources';
  import {
    Checkbox,
    Field,
    FormModal,
    FormStack,
    Input,
    LoadState,
    Select,
    type SelectOption,
  } from '@minot/ui';
  import { failureMessage } from '@minot/ui/ui/failure';
  import { parseOptionalInt } from '@minot/ui/ui/parse';

  /** Add mail to the feeds, or change how an added source is read. Only an
   *  address can change its name here: a label has Gmail's, a folder the server's. */
  interface Props {
    kind: SourceKind;
    /** The source to edit; null adds one. */
    source: FeedSource | null;
    /** The labels already added, by id, which cannot be added again. */
    addedLabelIds: string[];
    accounts: FeedMailAccount[];
    categoryOptions: SelectOption[];
    onSaved: (source: FeedSource) => void;
    onCancel: () => void;
  }

  let { kind, source, addedLabelIds, accounts, categoryOptions, onSaved, onCancel }: Props =
    $props();

  const MIN_INTERVAL = 5;
  const MAX_INTERVAL = 7 * 24 * 60;
  const MAX_NAME = 60;

  // Mounted per open, so the opening values are the whole story.
  const start = untrack(() => source);
  const noun = untrack(() => KIND[kind].noun);
  const readable = untrack(() => accounts.filter((account) => account.available));
  const only = readable.length === 1 ? readable[0] : null;

  let labelId = $state('');
  let name = $state(untrack(() => (kind === 'alias' ? (source?.label ?? '') : '')));
  let accountId = $state(only ? String(only.id) : '');
  let folder = $state(only?.default_folder ?? '');
  let category = $state(start?.category ?? '');
  let interval: string | number | null = $state(String(start?.poll_interval_minutes ?? 15));
  let groupBy: SourceGrouping = $state(start?.group_by ?? 'sender');
  let skipAuth = $state(start?.skip_auth ?? true);
  let skipTransactional = $state(start?.skip_transactional ?? true);

  const GROUPINGS: SelectOption[] = [
    { value: 'sender', label: 'One per sender or mailing list' },
    { value: 'label', label: `One for the whole ${noun}` },
  ];

  let labels: GmailLabel[] = $state([]);
  let loadingLabels = $state(untrack(() => kind === 'gmail' && !source));
  let loadError = $state('');
  /** A refusal that belongs beside one field, by the field's name. */
  let errors: Record<string, string> = $state({});

  const labelOptions: SelectOption[] = $derived(
    labels.map((label) => {
      const added = addedLabelIds.includes(label.id);
      return {
        value: label.id,
        label: label.name,
        disabled: added,
        description: added ? 'Already added' : undefined,
      };
    }),
  );
  const accountOptions: SelectOption[] = $derived(
    accounts.map((account) => ({
      value: String(account.id),
      label: account.label,
      disabled: !account.available,
      description: account.available ? account.address : account.reason,
    })),
  );
  const noLabels = $derived(
    kind === 'gmail' && !start && !loadingLabels && !loadError && labels.length === 0,
  );
  const complete = $derived.by(() => {
    if (kind === 'alias') return !!name.trim();
    if (start) return true;
    return kind === 'gmail' ? !!labelId : !!accountId && !!folder.trim();
  });

  async function loadLabels() {
    loadingLabels = true;
    loadError = '';
    try {
      labels = await getGmailLabels();
    } catch (e) {
      loadError = failureMessage(e);
    } finally {
      loadingLabels = false;
    }
  }

  onMount(() => {
    if (loadingLabels) void loadLabels();
  });

  /** Goes on to the account's own folder, unless one was typed. */
  function pickAccount(id: string) {
    const before = accounts.find((account) => String(account.id) === accountId);
    if (!folder.trim() || folder === before?.default_folder)
      folder = accounts.find((account) => String(account.id) === id)?.default_folder ?? '';
    accountId = id;
  }

  async function send(): Promise<FeedSource> {
    const reading = {
      category: category || null,
      group_by: groupBy,
      skip_auth: skipAuth,
      skip_transactional: skipTransactional,
    };
    if (kind === 'alias') {
      const settings = { name: name.trim(), ...reading };
      return start ? updateFeedSource(start.id, settings) : addFeedAddressSource(settings);
    }
    const settings = { ...reading, poll_interval_minutes: Number(interval) };
    if (start) return updateFeedSource(start.id, settings);
    return kind === 'gmail'
      ? addFeedSource(labelId, settings)
      : addFeedFolderSource(Number(accountId), folder.trim(), settings);
  }

  async function save() {
    errors = {};
    if (kind !== 'alias') {
      const minutes = parseOptionalInt(String(interval ?? ''), { min: MIN_INTERVAL });
      if (!minutes || minutes > MAX_INTERVAL) {
        errors.interval = `Use a whole number from ${MIN_INTERVAL} to ${MAX_INTERVAL} (7 days).`;
        return false;
      }
    }
    try {
      onSaved(await send());
    } catch (e) {
      const body = (e as { body?: { code?: string; field?: string } | null } | null)?.body;
      const field = body?.code === 'label_not_found' ? 'label' : body?.field;
      if (!field || !['label', 'name', 'account_id', 'folder'].includes(field)) throw e;
      errors[field] = failureMessage(e);
      if (field === 'label') labelId = '';
      return false;
    }
  }
</script>

<FormModal
  open={true}
  title="{start ? 'Edit' : 'Add'} {start ? noun : kind === 'alias' ? 'an address' : `a ${noun}`}"
  description={start && kind !== 'alias' ? start.label : undefined}
  submitLabel={start ? 'Save' : 'Add'}
  canSubmit={complete}
  onSubmit={save}
  {onCancel}
>
  <LoadState
    scope="card"
    loading={loadingLabels}
    loadingLabel="Reading your Gmail labels…"
    error={loadError}
    onRetry={loadLabels}
    empty={noLabels}
  >
    {#snippet emptyState()}
      <p class="caption">
        Your Gmail has no labels yet. Make one in Gmail, put the mail you want to read here under
        it, then come back.
      </p>
    {/snippet}
    <FormStack>
      {#if kind === 'alias'}
        <Field
          label="Name"
          error={errors.name}
          description={start ? undefined : 'For you alone. Istota makes the address itself.'}
        >
          <Input
            type="text"
            placeholder="Newsletters"
            maxlength={MAX_NAME}
            autocomplete="off"
            bind:value={name}
          />
        </Field>
      {:else if start}
        <!-- A label and a folder stay as they were added. -->
      {:else if kind === 'gmail'}
        <Field
          label="Gmail label"
          error={errors.label}
          description="Istota reads mail under this label only, and changes nothing in Gmail. What it reads becomes part of your feeds."
        >
          <Select
            bind:value={labelId}
            options={labelOptions}
            placeholder="Pick a label…"
            fullWidth
          />
        </Field>
      {:else}
        <Field label="Mail account" error={errors.account_id}>
          <Select
            bind:value={() => accountId, pickAccount}
            options={accountOptions}
            placeholder="Pick an account…"
            fullWidth
          />
        </Field>
        <Field
          label="Folder"
          error={errors.folder}
          description="As the mail server names it, for example INBOX/Newsletters. Istota reads this folder only, and changes nothing in it."
        >
          <Input type="text" autocomplete="off" spellcheck={false} bind:value={folder} />
        </Field>
      {/if}
      <Field
        label="Make feeds"
        description={start
          ? 'A change is for later mail. The feeds you have stay, and can be merged.'
          : `One feed for the whole ${noun} shows the sender on each post.`}
      >
        <Select bind:value={groupBy} options={GROUPINGS} fullWidth />
      </Field>
      <Field
        label="Category"
        description={start
          ? 'New feeds go here. Those still in the old category move too.'
          : 'New feeds go here. Each one can be moved later.'}
      >
        <Select bind:value={category} options={categoryOptions} fullWidth />
      </Field>
      {#if kind === 'alias'}
        <Checkbox
          bind:checked={skipTransactional}
          label="Hold receipts and payment notices"
          description="Held mail becomes no post. It waits with the messages of the address."
        />
        <Checkbox
          bind:checked={skipAuth}
          label="Hold sign-in mail"
          description="Login links, codes and password resets, told by their subject. If they become posts, a task that reads your feeds can read them too."
        />
        <p class="caption">
          Mail that asks you to confirm a subscription is always held, with a notice to you. Istota
          knows it by an English subject; in another language it becomes a post.
        </p>
      {:else}
        <Field
          label="Check every (minutes)"
          error={errors.interval}
          description={start ? 'A new interval starts after the next check.' : undefined}
        >
          <Input type="number" min={MIN_INTERVAL} max={MAX_INTERVAL} bind:value={interval} />
        </Field>
        <Checkbox bind:checked={skipTransactional} label="Skip receipts and payment notices" />
        <Checkbox
          bind:checked={skipAuth}
          label="Skip sign-in mail"
          description="Login links, codes and password resets, told by their subject. If you keep them, a task that reads your feeds can read them too. Istota's own sign-in mail is always left out."
        />
      {/if}
    </FormStack>
  </LoadState>
</FormModal>

<style>
  p {
    margin: 0;
  }
</style>
