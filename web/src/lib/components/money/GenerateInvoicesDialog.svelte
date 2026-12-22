<script lang="ts">
  import { onMount, untrack } from 'svelte';
  import {
    ApiError,
    generateInvoices,
    type ClientRow,
    type EntityRow,
    type GenerateInvoicesRequest,
    type GenerateInvoicesResponse,
    type GeneratedInvoice,
    type InvoiceRefusal,
  } from '$lib/money/api';
  import { Alert, Badge, Button, Field, Input, Modal, Select, type SelectOption } from '@minot/ui';
  import { formatMoney, formatTotals, totalsByCurrency } from '$lib/money/currency';
  import { exemptLimitWarnings } from '$lib/money/exemptLimit';

  interface Props {
    clients?: ClientRow[];
    entities?: EntityRow[];
    /**
     * Bill exactly these entries, with the etags they were read at. The filter
     * step is skipped and the preview runs as soon as the dialog opens.
     */
    selection?: { entry_uids: string[]; etags: Record<string, string> } | null;
    /** Called after invoices were issued; `matchedPreview` false keeps the dialog open. */
    onIssued: (result: GenerateInvoicesResponse, matchedPreview: boolean) => void;
    onClose: () => void;
  }

  let { clients = [], entities = [], selection = null, onIssued, onClose }: Props = $props();

  // Mounted fresh each time it opens, so the opening selection is the whole story.
  const fixed = untrack(() => selection);

  let open = $state(true);
  let client = $state('');
  let entity = $state('');
  let period = $state('');
  let step: 'filters' | 'preview' | 'issued' = $state(fixed ? 'preview' : 'filters');
  let busy = $state(false);
  let error = $state('');
  let previewed = $state<GenerateInvoicesResponse | null>(null);
  let issued = $state<GenerateInvoicesResponse | null>(null);
  // The filters the preview ran with: confirming repeats exactly these.
  let previewRequest: Omit<GenerateInvoicesRequest, 'dry_run'> | null = null;

  const clientOptions = $derived<SelectOption[]>([
    { value: '', label: 'All clients' },
    ...clients.map((c) => ({ value: c.key, label: c.name || c.key })),
  ]);

  const entityOptions = $derived<SelectOption[]>([
    { value: '', label: 'All entities' },
    ...entities.map((e) => ({ value: e.key, label: e.name || e.key })),
  ]);

  function filterRequest(): Omit<GenerateInvoicesRequest, 'dry_run'> {
    if (fixed) return { entry_uids: fixed.entry_uids, etags: fixed.etags };
    const request: Omit<GenerateInvoicesRequest, 'dry_run'> = {};
    if (client) request.client = client;
    if (entity) request.entity = entity;
    if (period) request.period = period;
    return request;
  }

  function describeError(e: unknown): string {
    if (e instanceof ApiError && e.status === 409 && Array.isArray(e.payload?.stale)) {
      return 'This work changed since the page loaded. Close, reload and try again.';
    }
    return e instanceof Error ? e.message : 'Failed to generate invoices';
  }

  async function runPreview() {
    busy = true;
    error = '';
    previewed = null;
    const request = filterRequest();
    try {
      previewed = await generateInvoices({ ...request, dry_run: true });
      previewRequest = request;
      step = 'preview';
    } catch (e) {
      error = describeError(e);
    } finally {
      busy = false;
    }
  }

  onMount(() => {
    if (fixed) runPreview();
  });

  function totalsOf(result: GenerateInvoicesResponse): number[] {
    return result.invoices.map((inv) => inv.total).sort((a, b) => a - b);
  }

  function refusalKey(refusal: InvoiceRefusal): string {
    return `${refusal.client_key}:${refusal.entity}`;
  }

  // The entity only where the client alone would not tell two refusals apart.
  function refusedClient(refusal: InvoiceRefusal): string {
    if (refused.filter((r) => r.client_key === refusal.client_key).length < 2) {
      return refusal.client;
    }
    const name = entities.find((e) => e.key === refusal.entity)?.name;
    return `${refusal.client} (${name || refusal.entity})`;
  }

  function refusedKeys(result: GenerateInvoicesResponse): string {
    return (result.refused ?? []).map(refusalKey).sort().join(',');
  }

  // The response's `total` adds every currency together; this does not.
  function summed(result: GenerateInvoicesResponse): string {
    const totals = totalsByCurrency(
      result.invoices,
      (inv) => inv.total,
      (inv) => inv.currency,
    );
    return totals.length > 0 ? formatTotals(totals) : formatMoney(0, '');
  }

  function sameAsPreview(preview: GenerateInvoicesResponse, result: GenerateInvoicesResponse) {
    if (preview.invoice_count !== result.invoice_count) return false;
    if (refusedKeys(preview) !== refusedKeys(result)) return false;
    const a = totalsOf(preview);
    const b = totalsOf(result);
    return a.every((total, i) => Math.abs(total - b[i]) < 0.005);
  }

  /**
   * Issuing answers 422 when it refused a client, after issuing the others;
   * read as a result, it matches a preview that named the same refusals.
   */
  function refusedRun(e: unknown): GenerateInvoicesResponse | null {
    if (!(e instanceof ApiError) || e.status !== 422) return null;
    const invoices = e.payload?.invoices;
    const refused = e.payload?.refused;
    if (!Array.isArray(invoices) || !Array.isArray(refused)) return null;
    return {
      status: 'refused',
      dry_run: false,
      invoice_count: invoices.length,
      total: invoices.reduce((sum: number, inv: GeneratedInvoice) => sum + inv.total, 0),
      invoices,
      refused,
      notifications: 'none',
    };
  }

  async function issue() {
    if (!previewed || !previewRequest || previewed.invoice_count === 0) return;
    busy = true;
    error = '';
    try {
      let result: GenerateInvoicesResponse;
      try {
        result = await generateInvoices({ ...previewRequest, dry_run: false });
      } catch (e) {
        const partial = refusedRun(e);
        if (!partial) throw e;
        result = partial;
      }
      const matched = sameAsPreview(previewed, result);
      if (matched) {
        open = false;
      } else {
        // Already issued, so no retry: say what happened and show it.
        issued = result;
        step = 'issued';
        error =
          result.invoice_count === 0
            ? 'No invoice was issued. The table says why.'
            : `The issued invoices differ from the preview: ${result.invoice_count} issued ` +
              `for ${summed(result)}, against ${previewed.invoice_count} previewed ` +
              `for ${summed(previewed)}.`;
      }
      onIssued(result, matched);
    } catch (e) {
      error = describeError(e);
    } finally {
      busy = false;
    }
  }

  // Enter in the period field moves the step on, as the primary button does.
  function submitStep() {
    if (busy) return;
    if (step === 'filters') void runPreview();
    else if (step === 'preview') void issue();
    else onClose();
  }

  const shown: GeneratedInvoice[] = $derived((issued ?? previewed)?.invoices ?? []);
  const refused: InvoiceRefusal[] = $derived((issued ?? previewed)?.refused ?? []);
  const count = $derived(previewed?.invoice_count ?? 0);
  const issueLabel = $derived(`Issue ${count} invoice${count === 1 ? '' : 's'}`);
  const ratesPending = $derived(shown.filter((inv) => inv.rate_pending).length);
  const limitWarnings = $derived(exemptLimitWarnings(shown, entities));
</script>

<Modal
  bind:open
  title={fixed ? 'Generate invoice' : 'Generate invoices'}
  onOpenChange={(next) => {
    if (!next) onClose();
  }}
  onsubmit={submitStep}
  {busy}
  width="640px"
>
  {#if step === 'filters'}
    <div class="vstack">
      <Field label="Client">
        <Select bind:value={client} options={clientOptions} fullWidth ariaLabel="Client" />
      </Field>
      <Field label="Entity">
        <Select bind:value={entity} options={entityOptions} fullWidth ariaLabel="Entity" />
      </Field>
      <Field
        label="Period"
        hint="Bills unbilled work dated on or before the end of this month, earlier months included. Leave it empty to bill all unbilled work."
      >
        <Input type="month" bind:value={period} />
      </Field>
    </div>
  {:else if busy && !previewed}
    <p class="caption">Building the preview…</p>
  {:else if shown.length === 0 && refused.length === 0 && previewed}
    <p class="caption">Nothing to invoice for these filters.</p>
  {:else if shown.length > 0 || refused.length > 0}
    {#if limitWarnings.length > 0}
      <div class="limit-alerts vstack">
        {#each limitWarnings as warning (warning.key)}
          <Alert variant={warning.variant} title={warning.title}>{warning.body}</Alert>
        {/each}
      </div>
    {/if}
    <table class="table table--fixed table--dense table--flush preview" aria-label="Invoices">
      <thead>
        <tr>
          <th scope="col" class="col-number">Invoice</th>
          <th scope="col" class="col-client">Client</th>
          <th scope="col" class="col-group">Group</th>
          <th scope="col" class="col-entries">Entries</th>
          <th scope="col" class="col-total num">Total</th>
        </tr>
      </thead>
      <tbody>
        {#each shown as inv (inv.invoice_number)}
          <tr>
            <td class="col-number number">{inv.invoice_number}</td>
            <td class="col-client">{inv.client}</td>
            <td class="col-group">{inv.group}</td>
            <td class="col-entries">
              <!-- The stack is inside the cell: a flex td stops being a table cell. -->
              <div class="entries">
                {#each inv.entry_descriptions as description, i (i)}
                  <span>{description || '(no description)'}</span>
                {/each}
              </div>
            </td>
            <td class="col-total num">{formatMoney(inv.total, inv.currency)}</td>
          </tr>
        {/each}
        {#each refused as refusal (refusalKey(refusal))}
          <tr class="refused">
            <td class="col-number"><Badge variant="danger" size="sm">Not issued</Badge></td>
            <td class="col-client">{refusedClient(refusal)}</td>
            <!-- Group's cell is kept so the reason spans Entries and Total on
                 every width: with Client and Group hidden on a phone, a
                 three-column span would add a column the header lacks. -->
            <td class="col-group"></td>
            <td class="refusal" colspan="2">
              <span class="refused-client">{refusedClient(refusal)}:{' '}</span>{refusal.detail}
            </td>
          </tr>
        {/each}
      </tbody>
    </table>
  {/if}

  {#if ratesPending > 0}
    <p class="caption notice">
      {ratesPending === 1 ? 'One invoice needs' : `${ratesPending} invoices need`} an NBP exchange rate
      that is not stored yet. Issuing fetches it, and issues nothing that needs it if that fails.
    </p>
  {/if}
  {#if step !== 'filters'}
    <p class="caption notice">No email is sent to clients.</p>
  {/if}

  {#if error}<p class="form-error" role="alert">{error}</p>{/if}

  {#snippet footer()}
    {#if step === 'issued'}
      <Button type="submit" variant="primary">Close</Button>
    {:else}
      <Button variant="secondary" onclick={onClose} disabled={busy}>Cancel</Button>
      {#if step === 'filters'}
        <Button type="submit" variant="primary" loading={busy} loadingLabel="Previewing…"
          >Preview</Button
        >
      {:else}
        {#if !fixed}
          <Button variant="secondary" onclick={() => (step = 'filters')} disabled={busy}
            >Back</Button
          >
        {/if}
        <Button
          type="submit"
          variant="primary"
          disabled={busy || count === 0}
          loading={busy && !!previewed}
          loadingLabel="Issuing…">{issueLabel}</Button
        >
      {/if}
    {/if}
  {/snippet}
</Modal>

<style>
  .limit-alerts {
    margin-bottom: var(--space-3);
  }

  /* Half the table's inline padding, so neighbouring cells sit a --space-2
     apart, as the grid this was before set them. Client and Group share what
     the fixed columns leave with Entries, which gets the larger share. */
  .preview {
    --table-cell-px: var(--space-1);
  }

  .preview td {
    vertical-align: baseline;
    overflow-wrap: anywhere;
  }

  .col-number {
    width: 6.5rem;
  }

  .col-entries {
    width: 35%;
  }

  .col-total {
    width: 5.5rem;
  }

  .number {
    font-family: var(--font-mono);
    font-size: var(--text-xs);
  }

  .entries {
    display: flex;
    flex-direction: column;
    color: var(--text-secondary);
  }

  .refusal {
    color: var(--status-danger-fg);
  }

  /* The client column is hidden on a phone, so the refusal names it there. */
  .refused-client {
    display: none;
  }

  .notice {
    margin: var(--space-3) 0 0;
  }

  .form-error {
    margin: var(--space-3) 0 0;
  }

  @media (max-width: 640px) {
    .col-number {
      width: 6rem;
    }
    .col-entries {
      width: auto;
    }
    .col-total {
      width: 5rem;
    }
    .col-client,
    .col-group {
      display: none;
    }
    .refused-client {
      display: inline;
    }
  }
</style>
