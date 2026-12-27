<script lang="ts" module>
  export type NewsletterMode = 'edit' | 'split' | 'merge';
</script>

<script lang="ts">
  import { untrack } from 'svelte';
  import {
    mergeNewsletter,
    splitNewsletter,
    updateNewsletter,
    type FeedNewsletter,
    type FeedSource,
  } from '$lib/api';
  import { Field, FormModal, FormStack, Input, Select, type SelectOption } from '@minot/ui';

  /** Rename or move one newsletter, split it in two, or merge it into another. */
  interface Props {
    mode: NewsletterMode;
    sourceId: number;
    newsletter: FeedNewsletter;
    /** The other newsletters under the label, by id. */
    mergeOptions: SelectOption[];
    categoryOptions: SelectOption[];
    onSaved: (source: FeedSource) => void;
    onCancel: () => void;
  }

  let { mode, sourceId, newsletter, mergeOptions, categoryOptions, onSaved, onCancel }: Props =
    $props();

  const MIN_MATCH_TEXT = 4;
  const WORDING = {
    edit: { title: 'Edit newsletter', submit: 'Save', busy: 'Saving…' },
    split: { title: 'Split newsletter', submit: 'Split', busy: 'Splitting…' },
    merge: { title: 'Merge newsletter', submit: 'Merge', busy: 'Merging…' },
  };
  const wording = $derived(WORDING[mode]);

  // Mounted per open, so the opening values are the whole story.
  const start = untrack(() => newsletter);
  let title = $state(untrack(() => (mode === 'edit' ? start.title : '')));
  let category = $state(start.category ?? '');
  let matchText = $state('');
  let into = $state('');
  let titleError = $state('');
  let matchTextError = $state('');

  function change(): Promise<FeedSource> {
    if (mode === 'merge') return mergeNewsletter(sourceId, start.id, Number(into));
    if (mode === 'split')
      return splitNewsletter(sourceId, start.id, {
        match_text: matchText.trim(),
        title: title.trim(),
      });
    return updateNewsletter(sourceId, start.id, {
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
        description="Its stored issues move there, and new ones follow. The newsletter you pick keeps its title and category. A merge cannot be undone."
      >
        <Select
          bind:value={into}
          options={mergeOptions}
          placeholder="Pick a newsletter…"
          fullWidth
        />
      </Field>
    {:else}
      {#if mode === 'split'}
        <Field
          label="Text to look for"
          error={matchTextError}
          description="New issues that contain this text go to a newsletter of their own. Use a line that appears in one of the two only, such as a line of its footer. Stored issues stay where they are."
        >
          <Input type="text" bind:value={matchText} autocomplete="off" />
        </Field>
      {/if}
      <Field label={mode === 'split' ? 'Title of the new newsletter' : 'Title'} error={titleError}>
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
