<script lang="ts">
  import { Alert } from '@minot/ui';
  import { around, english, type T } from '$lib/i18n/strings';

  let {
    hidden,
    diffOnly = false,
    t = english,
  }: {
    /** The job's `hidden_characters`. */
    hidden: boolean;
    /** Shown under a diff of changed lines rather than the whole text. */
    diffOnly?: boolean;
    /** The signed-out job approval page's translator; Settings passes none. */
    t?: T;
  } = $props();

  const notice = $derived(
    around(
      t(
        'page.hidden_characters.notice',
        'This text holds characters a browser does not draw. Where it is shown here they are spelled out as {example}, and the job reads them as part of its text.',
      ),
      'example',
    ),
  );
</script>

{#if hidden}
  <Alert appearance="inline" variant="warn">
    {notice[0]}<code>{'\\u{…}'}</code>{notice[1]}
    {#if diffOnly}{t(
        'page.hidden_characters.diff_only',
        'The changes above may not include them: choose the access below to read the whole text.',
      )}{/if}
  </Alert>
{/if}
