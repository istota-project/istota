<script lang="ts" module>
  export type MailFeedMode = 'edit' | 'split' | 'merge';
</script>

<script lang="ts">
  import { untrack } from 'svelte';
  import {
    mergeMailFeed,
    splitMailFeed,
    updateMailFeed,
    type MailFeed,
    type FeedSource,
  } from '$lib/api';
  import { Field, FormModal, FormStack, Input, Select, type SelectOption } from '@minot/ui';

  /** Rename or move one mail feed, split it in two, or merge it into another. */
  interface Props {
    mode: MailFeedMode;
    sourceId: number;
    mailFeed: MailFeed;
    /** The other feeds of the label, by id. */
    mergeOptions: SelectOption[];
    categoryOptions: SelectOption[];
    onSaved: (source: FeedSource) => void;
    onCancel: () => void;
  }

  let { mode, sourceId, mailFeed, mergeOptions, categoryOptions, onSaved, onCancel }: Props =
    $props();

  const MIN_MATCH_TEXT = 4;
  const WORDING = {
    edit: { title: 'Edit feed', submit: 'Save', busy: 'Saving…' },
    split: { title: 'Split feed', submit: 'Split', busy: 'Splitting…' },
    merge: { title: 'Merge feed', submit: 'Merge', busy: 'Merging…' },
  };
  const wording = $derived(WORDING[mode]);

  // Mounted per open, so the opening values are the whole story.
  const start = untrack(() => mailFeed);
  let title = $state(untrack(() => (mode === 'edit' ? start.title : '')));
  let category = $state(start.category ?? '');
  let matchText = $state('');
  let into = $state('');
  let titleError = $state('');
  let matchTextError = $state('');

  function change(): Promise<FeedSource> {
    if (mode === 'merge') return mergeMailFeed(sourceId, start.id, Number(into));
    if (mode === 'split')
      return splitMailFeed(sourceId, start.id, {
        match_text: matchText.trim(),
        title: title.trim(),
      });
    return updateMailFeed(sourceId, start.id, {
      title: title.trim(),
      category: category || null,
    });
  }

  async function save() {
    titleError = mode !== 'merge' && !title.trim() ? 'Enter a title.' : '';
    matchTextError =
      mode === 'split' && matchText.trim().length < MIN_MATCH_TEXT
        ? `Use at least ${MIN_MATCH_TEXT} characters.`
        : '';
    if (titleError || matchTextError) return false;
    onSaved(await change());
  }
</script>

<FormModal
  open={true}
  title={wording.title}
  description={mode === 'edit' ? undefined : start.title}
  submitLabel={wording.submit}
  busyLabel={wording.busy}
  canSubmit={mode !== 'merge' || !!into}
  onSubmit={save}
  {onCancel}
>
  <FormStack>
    {#if mode === 'merge'}
      <Field
        label="Merge into"
        description="Its posts move there, and later mail follows. The feed you pick keeps its title and category. A merge cannot be undone."
      >
        <Select
          bind:value={into}
          options={mergeOptions}
          placeholder="Pick a feed…"
          fullWidth
        />
      </Field>
    {:else}
      {#if mode === 'split'}
        <Field
          label="Text to look for"
          error={matchTextError}
          description="Later mail that contains this text, in the subject or the body, goes to a feed of its own. The posts you have stay where they are."
        >
          <Input type="text" bind:value={matchText} autocomplete="off" />
        </Field>
      {/if}
      <Field label={mode === 'split' ? 'Title of the new feed' : 'Title'} error={titleError}>
        <Input type="text" bind:value={title} autocomplete="off" />
      </Field>
      {#if mode === 'edit'}
        <Field label="Category">
          <Select bind:value={category} options={categoryOptions} fullWidth />
        </Field>
      {/if}
    {/if}
  </FormStack>
</FormModal>
