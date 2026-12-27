<script lang="ts">
  import { onMount, untrack } from 'svelte';
  import {
    addFeedSource,
    getGmailLabels,
    updateFeedSource,
    type FeedSource,
    type SourceGrouping,
    type GmailLabel,
  } from '$lib/api';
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

  /** Add a Gmail label to the feeds, or change how an added one is read. */
  interface Props {
    /** The label to edit; null adds one. */
    source: FeedSource | null;
    /** The labels already added, by id, which cannot be added again. */
    addedLabelIds: string[];
    categoryOptions: SelectOption[];
    onSaved: (source: FeedSource) => void;
    onCancel: () => void;
  }

  let { source, addedLabelIds, categoryOptions, onSaved, onCancel }: Props = $props();

  const MIN_INTERVAL = 5;
  const MAX_INTERVAL = 7 * 24 * 60;

  // Mounted per open, so the opening values are the whole story.
  const start = untrack(() => source);
  let labelId = $state('');
  let category = $state(start?.category ?? '');
  let interval: string | number | null = $state(String(start?.poll_interval_minutes ?? 15));
  let groupBy: SourceGrouping = $state(start?.group_by ?? 'sender');
  let skipAuth = $state(start?.skip_auth ?? true);
  let skipTransactional = $state(start?.skip_transactional ?? true);

  const GROUPINGS: SelectOption[] = [
    { value: 'sender', label: 'One per sender or mailing list' },
    { value: 'label', label: 'One for the whole label' },
  ];

  let labels: GmailLabel[] = $state([]);
  let loadingLabels = $state(!start);
  let loadError = $state('');
  let labelError = $state('');
  let intervalError = $state('');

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
  const noLabels = $derived(!start && !loadingLabels && !loadError && labels.length === 0);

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
    if (!start) void loadLabels();
  });

  async function save() {
    labelError = '';
    intervalError = '';
    const minutes = parseOptionalInt(String(interval ?? ''), { min: MIN_INTERVAL });
    if (!minutes || minutes > MAX_INTERVAL) {
      intervalError = `Use a whole number from ${MIN_INTERVAL} to ${MAX_INTERVAL} (7 days).`;
      return false;
    }
    const settings = {
      category: category || null,
      poll_interval_minutes: minutes,
      group_by: groupBy,
      skip_auth: skipAuth,
      skip_transactional: skipTransactional,
    };
    try {
      onSaved(
        start ? await updateFeedSource(start.id, settings) : await addFeedSource(labelId, settings),
      );
    } catch (e) {
      const code = (e as { body?: { code?: string } | null } | null)?.body?.code;
      if (code !== 'label_not_found') throw e;
      labelError = failureMessage(e);
      labelId = '';
      return false;
    }
  }
</script>

<FormModal
  open={true}
  title={start ? 'Edit label' : 'Add a label'}
  description={start?.label}
  submitLabel={start ? 'Save' : 'Add'}
  canSubmit={!!start || !!labelId}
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
      {#if !start}
        <Field
          label="Gmail label"
          error={labelError}
          description="Istota reads mail under this label only, and changes nothing in Gmail. What it reads becomes part of your feeds."
        >
          <Select
            bind:value={labelId}
            options={labelOptions}
            placeholder="Pick a label…"
            fullWidth
          />
        </Field>
      {/if}
      <Field
        label="Make feeds"
        description={start
          ? 'A change is for later mail. The feeds you have stay, and can be merged.'
          : 'One feed for the whole label shows the sender on each post.'}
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
      <Field
        label="Check every (minutes)"
        error={intervalError}
        description={start ? 'A new interval starts after the next check.' : undefined}
      >
        <Input type="number" min={MIN_INTERVAL} max={MAX_INTERVAL} bind:value={interval} />
      </Field>
      <Checkbox bind:checked={skipTransactional} label="Skip receipts and payment notices" />
      <Checkbox
        bind:checked={skipAuth}
        label="Skip sign-in mail"
        description="Login links, codes and password resets, told by their subject. If you keep them, a task that reads your feeds can read them too. Mail Istota itself sends you to sign in is always left out."
      />
    </FormStack>
  </LoadState>
</FormModal>
