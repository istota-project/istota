<script lang="ts">
  import { Mailbox } from '@lucide/svelte';
  import { Card } from '@minot/ui';
  import type { GroupDetail } from '$lib/api';
  import IndexRow from '$lib/components/workspace/IndexRow.svelte';

  let { accounts }: { accounts: NonNullable<GroupDetail['accounts']> } = $props();
</script>

<Card
  title="Accounts"
  description="Mailboxes that answer to this group. Every member gets their notes, alerts and questions."
>
  <ul class="list-reset">
    {#each accounts as account (account.account_id)}
      <IndexRow flush icon={Mailbox}>
        {#snippet name()}<span class="index-name">{account.label}</span>{/snippet}
        {#if account.label !== account.account_id}
          <span class="caption">{account.account_id}</span>
        {/if}
      </IndexRow>
    {/each}
  </ul>
</Card>
