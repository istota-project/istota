<script lang="ts">
  import { base } from '$app/paths';
  import { Alert, Disclosure } from '@minot/ui';
  import type { TaxAccountTotal } from '$lib/money/api';
  import { splitUncounted } from '$lib/money/uncountedAccounts';

  interface Props {
    accounts: TaxAccountTotal[];
    ledger: string | null;
    class?: string;
  }

  let { accounts, ledger, class: className = '' }: Props = $props();

  let split = $derived(splitUncounted(accounts));
  let one = $derived(accounts.length === 1);
</script>

<Alert appearance="inline" variant="info" class={className}>
  <p>
    {one ? 'One account' : `${accounts.length} accounts`} in {ledger} with postings this year
    {one ? 'is' : 'are'} not counted as self-employment{split.rest.length === 0 ? ':' : '.'}
    {#if split.rest.length === 0}<span class="names">{split.named.join(', ')}.</span>{/if}
    {#if split.income > 0}
      A missed income account makes the estimate too low.
    {/if}
  </p>
  {#if split.rest.length > 0}
    <p class="names">
      {split.income > 0 ? 'Income among them:' : 'None is an income account. Among them:'}
      {split.named.join(', ')}{split.income > split.named.length
        ? `, and ${split.income - split.named.length} more`
        : ''}.
    </p>
    <Disclosure summary="Show the other {split.rest.length}">
      <ul class="list-reset names">
        {#each split.rest as account (account)}<li>{account}</li>{/each}
      </ul>
    </Disclosure>
  {/if}
  {#snippet actions()}
    <a href="{base}/money/settings/taxes">Review the counted accounts</a>
  {/snippet}
</Alert>

<style>
  /* An account name has no space to break at. */
  .names {
    overflow-wrap: anywhere;
  }

  ul {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(min(16rem, 100%), 1fr));
    gap: var(--space-1) var(--space-3);
  }
</style>
