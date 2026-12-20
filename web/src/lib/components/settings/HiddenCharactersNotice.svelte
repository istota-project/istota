<script lang="ts">
  import { Alert } from '@minot/ui';

  let {
    hidden,
    diffOnly = false,
  }: {
    /** The job's `hidden_characters`. */
    hidden: boolean;
    /** Shown under a diff of changed lines rather than the whole text. */
    diffOnly?: boolean;
  } = $props();
</script>

{#if hidden}
  <Alert appearance="inline" variant="warn">
    This text holds characters a browser does not draw. Where it is shown here they are spelled out
    as <code>{'\\u{…}'}</code>, and the job reads them as part of its text.
    {#if diffOnly}The changes above may not include them: choose the access below to read the whole
      text.{/if}
  </Alert>
{/if}
