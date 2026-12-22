<script lang="ts">
  import { base } from '$app/paths';
  import {
    AuthError,
    cancelWalletPurchase,
    releaseWalletPurchase,
    type WalletPurchase,
    type WalletSettings,
  } from '$lib/api';
  import { Badge, Button, ConfirmDialog, EmptyState, Card, Timestamp } from '@minot/ui';
  import { createConfirm } from '@minot/ui/ui/confirm.svelte';
  let {
    purchases,
    precision,
    writable,
    moneyEnabled,
    onSaved,
    onError,
  }: {
    purchases: WalletPurchase[];
    precision: WalletSettings['currency_precision'];
    writable: boolean;
    moneyEnabled: boolean;
    onSaved: () => void;
    onError: (e: unknown) => void;
  } = $props();
  let busy = $state(false);
  const releasing = createConfirm<WalletPurchase>();
  function amount(purchase: WalletPurchase) {
    const digits = precision.exceptions[purchase.currency] ?? precision.default;
    const format = new Intl.NumberFormat(undefined, {
      style: 'currency',
      currency: purchase.currency,
      minimumFractionDigits: digits,
      maximumFractionDigits: digits,
    });
    return format.format(purchase.amount_cents / 10 ** digits);
  }
  async function cancel(id: number) {
    if (busy || !writable) return;
    busy = true;
    try {
      await cancelWalletPurchase(id);
      onSaved();
    } catch (e) {
      onError(e);
    } finally {
      busy = false;
    }
  }
  // A refusal rejects into the dialog, which stays open to say so; an expired
  // session goes to onError, the one place that ends it.
  async function release(id: number) {
    if (busy || !writable) return;
    busy = true;
    try {
      await releaseWalletPurchase(id);
      onSaved();
    } catch (e) {
      if (e instanceof AuthError) {
        onError(e);
        return;
      }
      throw e;
    } finally {
      busy = false;
    }
  }
</script>

<Card
  title="Purchases"
  description="The last 50 purchases, and older ones you can release. Amounts and outcomes are reported by the task."
>
  {#snippet actions()}{#if moneyEnabled}<Button
        href="{base}/money/transactions"
        variant="secondary"
        size="sm">Money transactions</Button
      >{/if}{/snippet}
  {#if purchases.length === 0}<EmptyState>No purchases yet.</EmptyState>{/if}
  <ul class="divided-list">
    {#each purchases as purchase (purchase.id)}
      <li class="purchase-row">
        <div class="purchase-main">
          <span>{purchase.merchant_host} · {amount(purchase)}</span>
          <span class="caption"
            ><Timestamp value={purchase.created_at} format="datetime" /> · {purchase.card_label}{purchase.approval ===
            'auto'
              ? ' · Auto'
              : purchase.approval === 'user'
                ? ' · Approved'
                : ''}</span
          >
          {#if purchase.releasable}<span class="caption"
              >Still counts toward the 30-day auto budget</span
            >{:else if purchase.budget_released_at}<span class="caption"
              >Released from the 30-day auto budget</span
            >{/if}
          {#if purchase.room_token}<a
              href="{base}/chat/r/{encodeURIComponent(purchase.room_token)}/t/{purchase.task_id}"
              >Task {purchase.task_id}</a
            >{/if}
        </div>
        <Badge size="sm">{purchase.state[0].toUpperCase() + purchase.state.slice(1)}</Badge>
        {#if ['held', 'authorized', 'filled'].includes(purchase.state)}<Button
            variant="secondary"
            size="sm"
            disabled={!writable || busy}
            onclick={() => cancel(purchase.id)}
            ariaLabel="Cancel purchase {purchase.id}">Cancel</Button
          >{:else if purchase.releasable}<Button
            variant="secondary"
            size="sm"
            disabled={!writable || busy}
            onclick={() => releasing.ask(purchase)}
            ariaLabel="Release purchase {purchase.id}">Release</Button
          >{/if}
      </li>
    {/each}
  </ul>
</Card>
<ConfirmDialog
  bind:open={releasing.open}
  title="Release purchase"
  message={releasing.target
    ? `The card was filled at ${releasing.target.merchant_host}, so the shop may have charged it. Check with your card issuer first. Are you sure you want to stop counting ${amount(releasing.target)} toward the 30-day auto budget?`
    : ''}
  confirmLabel="Release"
  busyLabel="Releasing…"
  onConfirm={() => releasing.target && release(releasing.target.id)}
/>

<style>
  .purchase-row {
    display: flex;
    flex-wrap: wrap;
    gap: var(--space-2);
    align-items: center;
  }
  .purchase-main {
    display: flex;
    flex-direction: column;
    flex: 1;
    min-width: 0;
    overflow-wrap: anywhere;
  }
</style>
