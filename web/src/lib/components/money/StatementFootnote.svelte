<script lang="ts">
  interface Props {
    currency: string;
    /** The date balance-sheet accounts convert at; used with `balances`. */
    rateDate?: string;
    /** `Account: amount` for each native amount that did not convert. */
    unconverted: string[];
    /** Say how income and expenses convert as well as balances. */
    balances?: boolean;
    /** False when nothing was converted, for want of an operating currency to convert to. */
    converted?: boolean;
  }

  let { currency, rateDate, unconverted, balances = false, converted = true }: Props = $props();
</script>

<div class="statement-footnote caption">
  <p>
    {#if !converted}
      The ledger sets no operating currency, so the totals count {currency
        ? `${currency} only`
        : 'nothing'}.
    {:else if balances}
      In {currency}: balances at the rates of {rateDate}, income and expenses at the rate on each
      posting's date. Securities count at cost.
    {:else}
      In {currency}: each posting at the rate on its date.
    {/if}
  </p>
  {#if unconverted.length > 0}
    <p>{converted ? 'Not converted, for want of a rate or a cost:' : 'Not counted:'}</p>
    <ul>
      {#each unconverted as line (line)}
        <li class="num">{line}</li>
      {/each}
    </ul>
  {/if}
</div>

<style>
  .statement-footnote {
    padding: var(--space-3) var(--space-3) 0;
  }

  .statement-footnote p,
  .statement-footnote ul {
    margin: 0 0 var(--space-1);
  }

  .statement-footnote ul {
    padding-left: var(--space-4);
  }

  .statement-footnote li {
    text-align: left;
  }
</style>
