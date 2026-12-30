<script lang="ts">
  import { untrack } from 'svelte';
  import type {
    BriefingBlock,
    BriefingBlockSave,
    BriefingSourceDraft,
    EmailAccount,
  } from '$lib/api';
  import {
    Button,
    ConfirmDialog,
    Field,
    FormGrid,
    FormModal,
    FormStack,
    Input,
    Select,
    TextArea,
    type SelectOption,
  } from '@minot/ui';
  import { createDraft } from '@minot/ui/ui/draft.svelte';
  import BriefingPreview from './BriefingPreview.svelte';
  import SourceList from './SourceList.svelte';

  interface Props {
    initial: BriefingBlockSave;
    savedBlocks: BriefingBlock[];
    sourceKinds: string[];
    browseOptions: SelectOption[];
    rssOptions: SelectOption[];
    sharedBlockOptions: SelectOption[];
    feedsAvailable: boolean;
    feedsFailed?: boolean;
    allowPreview?: boolean;
    allowSourceDisable?: boolean;
    /** Sources alone: written instructions have no use for the rest of a block. */
    sourcesOnly?: boolean;
    /** An As is block is copied with no model, as in a group briefing, so there
     *  is nothing to instruct. A personal one still goes through the model. */
    copiesAsIs?: boolean;
    userId?: string;
    fileOptions?: string[];
    calendarOptions?: SelectOption[];
    emailAccounts?: EmailAccount[];
    newsletterAddresses?: string[];
    onSave: (payload: BriefingBlockSave) => Promise<void>;
    onCancel: () => void;
  }
  let {
    initial,
    savedBlocks,
    sourceKinds,
    browseOptions,
    rssOptions,
    sharedBlockOptions,
    feedsAvailable,
    feedsFailed = false,
    allowPreview = true,
    allowSourceDisable = true,
    sourcesOnly = false,
    copiesAsIs = false,
    userId = '',
    fileOptions = [],
    calendarOptions = [],
    emailAccounts = [],
    newsletterAddresses,
    onSave,
    onCancel,
  }: Props = $props();

  const original = untrack(() => JSON.parse(JSON.stringify(initial)) as BriefingBlockSave);
  const form = createDraft({
    ...original,
    title: original.title ?? '',
    directive: original.directive ?? '',
    render_mode: original.render_mode ?? 'synthesis',
    options: original.options ?? {},
    sources: original.sources ?? [],
  });
  const noun = $derived(sourcesOnly ? 'source' : 'block');
  let saving = $state(false);
  let previewing = $state(false);
  let titleError = $state('');
  let discard = $state(false);
  let open = $state(true);
  const width = $derived.by(() => {
    const value = (form.value.options.presentation as { width?: string } | null)?.width;
    return value === 'wide' || value === 'full' ? value : 'auto';
  });
  const WIDTHS: SelectOption[] = [
    { value: 'auto', label: 'Automatic', description: 'One column' },
    { value: 'wide', label: 'Wide', description: 'Two columns' },
    { value: 'full', label: 'Full width', description: 'Every column' },
  ];
  const FORMATS: SelectOption[] = [
    {
      value: 'synthesis',
      label: 'Summarized',
      description: 'The model writes it from the sources',
    },
    { value: 'structured', label: 'As is', description: 'The sources, with no rewriting' },
  ];

  function close() {
    if (form.dirty) {
      open = true;
      discard = true;
    } else onCancel();
  }

  function setWidth(value: string) {
    const presentation = form.value.options.presentation;
    form.value.options = {
      ...form.value.options,
      presentation: {
        ...(presentation && typeof presentation === 'object' && !Array.isArray(presentation)
          ? presentation
          : {}),
        width: value,
      },
    };
  }

  function setOption(key: string, value: unknown) {
    const options = { ...form.value.options };
    if (value === '' || value === undefined) delete options[key];
    else options[key] = value;
    form.value.options = options;
  }

  function sourceError(source: BriefingSourceDraft): string {
    if (source.enabled === false) return '';
    const config = source.config ?? {};
    if (source.kind === 'rss' && !config.feed_ref) return 'Choose a feed or category.';
    if (source.kind === 'browse' && !config.preset && !String(config.url ?? '').trim())
      return 'Choose a site or enter a URL.';
    if (['todos', 'notes', 'reminders'].includes(source.kind) && !String(config.path ?? '').trim())
      return 'Enter a file path.';
    if (source.kind === 'shared_block' && !config.name) return 'Choose a shared block.';
    return '';
  }

  async function save() {
    titleError = form.value.title.trim() ? '' : 'Title is required.';
    if (titleError) throw new Error(titleError);
    if (!form.value.id && form.value.sources.length === 0)
      throw new Error('Add at least one source.');
    for (let index = 0; index < form.value.sources.length; index++) {
      const message = sourceError(form.value.sources[index]);
      if (message) throw new Error(`Source ${index + 1}: ${message}`);
    }
    const count = form.value.options.story_count;
    if (count !== undefined && (!Number.isInteger(count) || Number(count) < 1)) {
      throw new Error('Story count must be a positive whole number.');
    }
    saving = true;
    try {
      const payload = JSON.parse(JSON.stringify(form.value)) as BriefingBlockSave;
      payload.title = form.value.title.trim();
      // Reading old malformed presentation defaults to auto; new writes are valid.
      const presentation = payload.options?.presentation;
      payload.options = {
        ...payload.options,
        presentation: {
          ...(presentation && typeof presentation === 'object' && !Array.isArray(presentation)
            ? presentation
            : {}),
          width,
        },
      };
      await onSave(payload);
    } finally {
      saving = false;
    }
  }
</script>

<FormModal
  bind:open
  title={form.value.id ? `Edit ${noun}` : `New ${noun}`}
  width="640px"
  submitLabel={`Save ${noun}`}
  onSubmit={save}
  onCancel={close}
>
  <FormStack disabled={saving}>
    {#if !sourcesOnly}
      <Field label="Title" error={titleError}>
        <Input bind:value={form.value.title} />
      </Field>
    {/if}
    <SourceList
      bind:sources={form.value.sources}
      kinds={sourceKinds}
      unavailableKinds={feedsAvailable ? [] : ['rss']}
      allowDisable={allowSourceDisable}
      {browseOptions}
      {rssOptions}
      {feedsFailed}
      {sharedBlockOptions}
      {userId}
      {fileOptions}
      {calendarOptions}
      {emailAccounts}
      {newsletterAddresses}
    />
    {#if feedsFailed && sourceKinds.includes('rss')}
      <p class="caption">Feeds could not be loaded, so a feed source cannot be added.</p>
    {:else if !feedsAvailable && sourceKinds.includes('rss')}
      <p class="caption">Enable Feeds and subscribe to a feed first to use a feed source.</p>
    {/if}
    {#if !sourcesOnly}
      <FormGrid min="14rem">
        <Field label="Format">
          <Select
            value={form.value.render_mode}
            options={FORMATS}
            fullWidth
            ariaLabel="Format"
            onValueChange={(value) => {
              form.value.render_mode = value;
            }}
          />
        </Field>
        <Field
          label="Width"
          hint="How much of the page the block takes on a wide screen, from the next edition on."
        >
          <Select
            value={width}
            options={WIDTHS}
            fullWidth
            ariaLabel="Width"
            onValueChange={setWidth}
          />
        </Field>
      </FormGrid>
      {#if !(copiesAsIs && form.value.render_mode === 'structured')}
        <Field label="Instructions" hint="How to treat this block's sources. Optional.">
          <TextArea bind:value={form.value.directive} rows={3} />
        </Field>
        <FormGrid min="14rem">
          <Field label="Story count" hint="Leave blank to let the model decide.">
            <Input
              type="number"
              min="1"
              step="1"
              value={(form.value.options.story_count as number) ?? ''}
              oninput={(event) =>
                setOption(
                  'story_count',
                  event.currentTarget.value === '' ? undefined : Number(event.currentTarget.value),
                )}
            />
          </Field>
          <Field label="Tone" hint="A word or two, such as brief or conversational.">
            <Input
              value={(form.value.options.tone as string) ?? ''}
              oninput={(event) => setOption('tone', event.currentTarget.value)}
            />
          </Field>
        </FormGrid>
      {/if}
    {/if}
  </FormStack>
  {#snippet extraActions()}
    {#if allowPreview}
      <Button
        variant="secondary"
        onclick={() => {
          previewing = true;
        }}
        disabled={saving}>Preview</Button
      >
    {/if}
  {/snippet}
</FormModal>

{#if previewing}
  <BriefingPreview
    briefingName={form.value.briefing_name ?? ''}
    blocks={savedBlocks}
    draft={form.value}
    onClose={() => {
      previewing = false;
    }}
  />
{/if}

{#if discard}
  <ConfirmDialog
    open={true}
    title={`Discard ${noun} changes`}
    message="Are you sure you want to discard your unsaved changes?"
    confirmLabel="Discard changes"
    cancelLabel="Keep editing"
    onConfirm={onCancel}
    onCancel={() => {
      discard = false;
      open = true;
    }}
  />
{/if}
