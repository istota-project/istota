<script lang="ts">
  // A ledger account's name, the same wherever one is shown as a value: plain
  // monospace with no chip behind it, so a long name wraps after a colon and
  // its second line starts where the first did.

  interface Props {
    name: string;
    /** A fallback rather than an account somebody set. */
    muted?: boolean;
  }

  let { name, muted = false }: Props = $props();
</script>

<span class="mono account-name" class:muted
  >{#each name.split(':') as part, i (i)}{#if i > 0}:<wbr />{/if}{part}{/each}</span
>

<style>
  .account-name {
    font-size: var(--text-xs);
    overflow-wrap: anywhere;
  }
</style>
