<script lang="ts">
  import { onMount, untrack } from 'svelte';
  import { getInvoiceCandidates, getPaymentCandidates, linkInvoicePayment } from '$lib/money/api';
  import { Badge, Button, EmptyState, Modal } from '@minot/ui';
  import { formatDate } from '@minot/ui/dateFormat';
  import { formatMoney } from '$lib/money/currency';

  /**
   * Link an invoice to the ledger credit that paid it, from either side:
   * an open invoice lists credits, a credit lists open invoices.
   */
  type Target =
    | { kind: 'invoice'; invoiceNumber: string }
    | { kind: 'transaction'; ledgerTxnId: string; ledger?: string };

  interface Props {
    target: Target;
    onLinked: (invoiceNumber: string) => void;
    onClose: () => void;
  }

  let { target, onLinked, onClose }: Props = $props();

  interface Choice {
    invoiceNumber: string;
    ledgerTxnId: string;
    date: string;
    label: string;
    detail: string;
    amount: number;
    currency: string;
    fits: boolean;
    inReview: boolean;
    mayHavePaid: string | null;
  }

  // Mounted fresh for each link, so the target it opened with is the whole story.
  const fixed = untrack(() => target);
  let open = $state(true);
  let phase: 'loading' | 'ready' | 'failed' = $state('loading');
  let loadError = $state('');
  let intro = $state('');
  let alreadyPaid: string | null = $state(null);
  let choices: Choice[] = $state([]);
  let busy = $state('');
  let error = $state('');

  const title =
    fixed.kind === 'invoice' ? `Match payment for ${fixed.invoiceNumber}` : 'Mark as payment for…';

  onMount(async () => {
    try {
      if (fixed.kind === 'invoice') {
        const resp = await getPaymentCandidates(fixed.invoiceNumber);
        intro = `Credits into ${resp.bank_account} on or after the invoice date that have not paid an invoice, nearest ${formatMoney(resp.total, resp.currency)} first.`;
        choices = resp.candidates.map((c) => ({
          invoiceNumber: fixed.invoiceNumber,
          ledgerTxnId: c.ledger_txn_id,
          date: c.date,
          label: c.payee || '(no payee)',
          detail: c.account,
          amount: c.amount,
          currency: c.currency,
          fits: c.fits,
          inReview: c.in_review,
          mayHavePaid: c.may_have_paid ?? null,
        }));
      } else {
        const resp = await getInvoiceCandidates(fixed.ledgerTxnId, fixed.ledger);
        alreadyPaid = resp.paid_invoice;
        intro = `${formatMoney(resp.credit.amount, resp.credit.currency)} from ${resp.credit.payee || '(no payee)'} on ${formatDate(resp.credit.date)}, into ${resp.credit.account}.`;
        choices = resp.invoices.map((inv) => ({
          invoiceNumber: inv.invoice_number,
          ledgerTxnId: fixed.ledgerTxnId,
          date: inv.date,
          label: inv.invoice_number,
          detail: inv.client,
          amount: inv.total,
          currency: inv.currency,
          fits: inv.fits,
          inReview: false,
          mayHavePaid: null,
        }));
      }
      phase = 'ready';
    } catch (e) {
      loadError = e instanceof Error ? e.message : 'Could not load the candidates';
      phase = 'failed';
    }
  });

  async function choose(choice: Choice) {
    if (busy) return;
    busy = choice.ledgerTxnId + choice.invoiceNumber;
    error = '';
    try {
      await linkInvoicePayment(choice.invoiceNumber, choice.ledgerTxnId);
      onLinked(choice.invoiceNumber);
    } catch (e) {
      error = e instanceof Error ? e.message : 'Could not link the payment';
    } finally {
      busy = '';
    }
  }
</script>

<Modal
  bind:open
  {title}
  onOpenChange={(next) => {
    if (!next) onClose();
  }}
  busy={!!busy}
  width="560px"
>
  {#if phase === 'loading'}
    <p class="caption">Loading…</p>
  {:else if phase === 'failed'}
    <p class="form-error" role="alert">{loadError}</p>
  {:else if alreadyPaid}
    <p>This credit already paid {alreadyPaid}. Mark that invoice pending to link it elsewhere.</p>
  {:else}
    <p class="caption intro">{intro}</p>
    {#if choices.length === 0}
      <EmptyState size="sm">
        {fixed.kind === 'invoice'
          ? 'No credit could pay this invoice.'
          : 'No open invoice fits this credit.'}
      </EmptyState>
    {:else}
      <ul class="choices">
        {#each choices as choice (choice.ledgerTxnId + choice.invoiceNumber)}
          <li>
            <span class="caption when">{formatDate(choice.date)}</span>
            <span class="what">
              <span class="label">{choice.label}</span>
              <span class="caption">{choice.detail}</span>
              {#if choice.mayHavePaid}
                <span class="caption">May already have paid {choice.mayHavePaid}</span>
              {/if}
              {#if !choice.fits}
                <span class="caption">Amount differs from the invoice total</span>
              {/if}
            </span>
            <span class="amount num">{formatMoney(choice.amount, choice.currency)}</span>
            <span class="action">
              {#if choice.inReview}
                <Badge size="sm" tone="subtle" uppercase={false}>In review</Badge>
              {/if}
              <Button
                size="sm"
                variant="secondary"
                disabled={!choice.fits || !!busy}
                loading={busy === choice.ledgerTxnId + choice.invoiceNumber}
                loadingLabel="Saving…"
                onclick={() => choose(choice)}>Mark paid</Button
              >
            </span>
          </li>
        {/each}
      </ul>
      <p class="caption notice">
        Nothing is posted to the ledger: the credit already booked the income.
      </p>
    {/if}
  {/if}

  {#if error}<p class="form-error" role="alert">{error}</p>{/if}

  {#snippet footer()}
    <Button variant="secondary" onclick={onClose} disabled={!!busy}>Close</Button>
  {/snippet}
</Modal>

<style>
  .intro {
    margin: 0 0 var(--space-3);
  }

  .choices {
    list-style: none;
    margin: 0;
    padding: 0;
  }

  .choices li {
    display: flex;
    align-items: baseline;
    gap: var(--space-3);
    padding: var(--space-2) 0;
    border-top: 1px solid var(--border-subtle);
  }

  .when {
    flex-shrink: 0;
    min-width: 6.5rem;
  }

  .what {
    flex: 1;
    min-width: 0;
    display: flex;
    flex-direction: column;
    overflow-wrap: anywhere;
  }

  .amount {
    flex-shrink: 0;
  }

  .action {
    flex-shrink: 0;
    display: inline-flex;
    align-items: center;
    gap: var(--space-2);
  }

  .notice,
  .form-error {
    margin: var(--space-3) 0 0;
  }
</style>
