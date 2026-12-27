<script lang="ts">
  import { Badge } from '@minot/ui';

  /** A lab result's flag: H, L, or C for critical. */
  interface Props {
    flag: string;
  }

  let { flag }: Props = $props();
</script>

<span class="lab-flag" class:critical={flag === 'C'}
  ><Badge size="sm" variant={flag === 'H' ? 'danger' : flag === 'L' ? 'info' : 'neutral'}
    >{flag}</Badge
  ></span
>

<style>
  .lab-flag {
    display: inline-flex;
  }
  /* One width for H, L and C, so a column of them lines up. */
  .lab-flag :global(.badge) {
    min-width: 1.5rem;
    justify-content: center;
  }
  /* Critical is a step above High, so it keeps a solid saturated fill rather
     than the tinted one. */
  .critical {
    --badge-bg: var(--status-critical-bg);
    --badge-fg: var(--status-critical-fg);
  }
</style>
