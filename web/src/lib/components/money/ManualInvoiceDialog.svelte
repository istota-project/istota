<script lang="ts">
  import {
    createInvoice,
    type ClientRow,
    type CreateInvoiceResponse,
    type EntityRow,
    type ManualInvoiceItem,
    type ServiceRow,
  } from '$lib/money/api';
  import {
    RYCZALT_RATE_OPTIONS,
    MANUAL_LINE_VAT_RATE_OPTIONS,
    pkwiuError,
  } from '$lib/money/vatOptions';
  import { quantityFieldFor } from '$lib/money/workEntryPayload';
  import {
    Button,
    Field,
    FormModal,
    IconButton,
    Input,
    Select,
    type SelectOption,
  } from '@minot/ui';
  import { X } from '@lucide/svelte';

  interface Props {
    clients?: ClientRow[];
    entities?: EntityRow[];
    services?: ServiceRow[];
    /** The entity a client with none of its own bills under. */
    defaultEntity?: string;
    onCreated: (result: CreateInvoiceResponse) => void;
    onCancel: () => void;
  }

  let {
    clients = [],
    entities = [],
    services = [],
    defaultEntity = '',
    onCreated,
    onCancel,
  }: Props = $props();

  interface Line {
    id: number;
    /** A configured service billed by quantity, or '' for an amount typed here. */
    service: string;
    qty: string;
    amount: string;
    description: string;
    /** What an amount line states for a Polish invoice; a service line takes these from the service. */
    unit: string;
    pkwiu: string;
    ryczaltRate: string;
    vatRate: string;
  }

  let nextId = 1;
  function blankLine(): Line {
    return {
      id: nextId++,
      service: '',
      qty: '',
      amount: '',
      description: '',
      unit: '',
      pkwiu: '',
      ryczaltRate: '',
      vatRate: '',
    };
  }

  let open = $state(true);
  let client = $state('');
  let entity = $state('');
  let lines: Line[] = $state([blankLine()]);

  const clientOptions = $derived<SelectOption[]>(
    clients.map((c) => ({ value: c.key, label: c.name || c.key })),
  );

  const entityOptions = $derived<SelectOption[]>([
    { value: '', label: 'Client default' },
    ...entities.map((e) => ({ value: e.key, label: e.name || e.key })),
  ]);

  // A service line carries a quantity only, the same as `invoice create
  // --service`; an amount-priced ("other") service has nothing to bill that
  // way, so it is entered as an amount line instead.
  const serviceOptions = $derived<SelectOption[]>([
    { value: '', label: 'Amount' },
    ...services
      .filter((s) => quantityFieldFor(s.type) !== 'amount')
      .map((s) => ({ value: s.key, label: s.display_name || s.key })),
  ]);

  // The entity this invoice is issued by: the one picked, else the client's, else the default.
  const billingEntity = $derived.by(() => {
    const key = entity || clients.find((c) => c.key === client)?.entity || defaultEntity;
    return entities.find((e) => e.key === key);
  });
  const polish = $derived(billingEntity?.jurisdiction === 'PL');
  // Only a VAT-registered entity charges a rate; an exempt one's domestic lines are always zw.
  const chargesVat = $derived(polish && billingEntity?.vat_status === 'registered');

  function serviceOf(line: Line): ServiceRow | undefined {
    return services.find((s) => s.key === line.service);
  }

  function num(raw: string): number | null {
    const trimmed = raw.trim();
    if (!trimmed) return null;
    const parsed = Number(trimmed);
    return Number.isFinite(parsed) ? parsed : null;
  }

  function itemOf(line: Line): ManualInvoiceItem | null {
    const description = line.description.trim();
    if (!line.service) {
      const amount = num(line.amount);
      if (amount == null || (polish && pkwiuError(line.pkwiu))) return null;
      const item: ManualInvoiceItem = { description, amount };
      if (polish) {
        if (line.unit.trim()) item.unit = line.unit.trim();
        if (line.pkwiu.trim()) item.pkwiu = line.pkwiu.trim();
        if (line.ryczaltRate) item.ryczalt_rate = line.ryczaltRate;
        if (chargesVat && line.vatRate) item.vat_rate = line.vatRate;
      }
      return item;
    }
    if (quantityFieldFor(serviceOf(line)?.type) === 'none') {
      return { service: line.service, description };
    }
    const qty = num(line.qty);
    return qty == null ? null : { service: line.service, qty, description };
  }

  const items = $derived(lines.map(itemOf));
  const canCreate = $derived(!!client && items.length > 0 && items.every((item) => item !== null));

  function addLine() {
    lines = [...lines, blankLine()];
  }

  function removeLine(id: number) {
    lines = lines.filter((line) => line.id !== id);
  }

  async function submit() {
    const body: Parameters<typeof createInvoice>[0] = {
      client,
      items: items as ManualInvoiceItem[],
    };
    if (entity) body.entity = entity;
    onCreated(await createInvoice(body));
  }
</script>

<FormModal
  bind:open
  title="New manual invoice"
  width="560px"
  submitLabel="Create invoice"
  busyLabel="Creating…"
  canSubmit={canCreate}
  onSubmit={submit}
  {onCancel}
>
  <div class="head">
    <Field label="Client">
      <Select bind:value={client} options={clientOptions} fullWidth ariaLabel="Client" />
    </Field>
    <Field label="Entity">
      <Select bind:value={entity} options={entityOptions} fullWidth ariaLabel="Entity" />
    </Field>
  </div>

  <span class="micro-label">Lines</span>
  {#each lines as line, i (line.id)}
    {@const wants = line.service ? quantityFieldFor(serviceOf(line)?.type) : 'amount'}
    {@const taxed = polish && wants === 'amount'}
    {@const pkwiuProblem = taxed ? pkwiuError(line.pkwiu) : ''}
    <!-- One grid for the line and its Polish fields, so their columns and edges match. -->
    <div
      class="line"
      class:removable={lines.length > 1}
      class:taxed
      class:vat={taxed && chargesVat}
    >
      <Field label="Bill by">
        <Select
          bind:value={line.service}
          options={serviceOptions}
          fullWidth
          ariaLabel="Bill by, line {i + 1}"
        />
      </Field>
      {#if wants === 'amount'}
        <Field label="Amount">
          <Input bind:value={line.amount} inputmode="decimal" placeholder="e.g. 1200" />
        </Field>
      {:else if wants === 'qty'}
        <Field label={serviceOf(line)?.type === 'days' ? 'Days' : 'Hours'}>
          <Input bind:value={line.qty} inputmode="decimal" placeholder="e.g. 3" />
        </Field>
      {:else}
        <p class="caption flat">Flat rate</p>
      {/if}
      <Field label="Description" class="line-description">
        <Input bind:value={line.description} placeholder="Optional" />
      </Field>
      {#if lines.length > 1}
        <span class="line-remove">
          <IconButton label="Remove line {i + 1}" onclick={() => removeLine(line.id)} icon={X} />
        </span>
      {/if}
      {#if taxed}
        {#snippet unitField()}
          <Field label="Unit" class="line-unit">
            <Input bind:value={line.unit} placeholder="szt." />
          </Field>
        {/snippet}
        {#snippet pkwiuField()}
          <Field label="PKWiU" error={pkwiuProblem} class="line-pkwiu">
            <Input
              bind:value={line.pkwiu}
              placeholder="Optional"
              monospace
              invalid={!!pkwiuProblem}
              autocomplete="off"
            />
          </Field>
        {/snippet}
        <!-- The markup follows the order on screen, so Tab moves left to right. -->
        {#if chargesVat}
          {@render pkwiuField()}
          {@render unitField()}
          <Field label="VAT rate" class="line-vat">
            <Select
              bind:value={line.vatRate}
              options={MANUAL_LINE_VAT_RATE_OPTIONS}
              fullWidth
              ariaLabel="VAT rate, line {i + 1}"
            />
          </Field>
        {:else}
          {@render unitField()}
          {@render pkwiuField()}
        {/if}
        <Field label="Ryczałt rate" class="line-rate">
          <Select
            bind:value={line.ryczaltRate}
            options={RYCZALT_RATE_OPTIONS}
            fullWidth
            ariaLabel="Ryczałt rate, line {i + 1}"
          />
        </Field>
      {/if}
    </div>
  {/each}
  <div class="add-line">
    <Button variant="secondary" size="sm" onclick={addLine}>Add line</Button>
  </div>

  {#if chargesVat}
    <p class="caption">
      VAT rate, unit, PKWiU and ryczałt rate go on the Polish invoice. A service line takes them
      from the service. VAT is charged only to a buyer in Poland.
    </p>
  {:else if polish}
    <p class="caption">
      Unit, PKWiU and ryczałt rate go on the Polish invoice. A service line takes them from the
      service.
    </p>
  {/if}
  <p class="caption">No email is sent to clients.</p>
</FormModal>

<style>
  .head {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: var(--space-3);
    margin-bottom: var(--space-4);
  }

  .line {
    display: grid;
    grid-template-columns: 8rem 6rem minmax(0, 1fr) 8rem;
    gap: var(--space-2);
    align-items: end;
    margin-top: var(--space-2);
  }

  .line.removable {
    grid-template-columns: 8rem 6rem minmax(0, 1fr) 8rem auto;
  }

  .line :global(.line-description) {
    grid-column: 3 / 5;
  }

  .line-remove {
    grid-column: 5;
    grid-row: 1;
  }

  /* The Polish fields: a second row, top-aligned so a PKWiU error moves nothing. */
  .line :global(.line-vat),
  .line :global(.line-unit),
  .line :global(.line-pkwiu),
  .line :global(.line-rate) {
    grid-row: 2;
    align-self: start;
  }

  .line :global(.line-unit) {
    grid-column: 1;
  }

  .line :global(.line-pkwiu) {
    grid-column: 2 / 4;
  }

  .line :global(.line-rate) {
    grid-column: 4;
  }

  /* A VAT-registered entity's line, in the invoice's column order. PKWiU takes the wide first
     column: the third shrinks to almost nothing once a remove button joins the row. */
  @media (min-width: 641px) {
    .line.vat :global(.line-pkwiu) {
      grid-column: 1;
    }

    .line.vat :global(.line-unit) {
      grid-column: 2;
    }

    .line.vat :global(.line-vat) {
      grid-column: 3;
    }
  }

  /* Two rows a line: a rule says where the next line starts. */
  .line.taxed + .line,
  .line + .line.taxed {
    margin-top: var(--space-3);
    padding-top: var(--space-3);
    border-top: 1px solid var(--border-subtle);
  }

  .flat {
    margin: 0;
    align-self: center;
  }

  .add-line {
    margin: var(--space-3) 0;
  }

  @media (max-width: 640px) {
    .head {
      grid-template-columns: 1fr;
    }
    .line {
      grid-template-columns: 1fr 1fr;
    }
    .line.removable {
      grid-template-columns: 1fr 1fr auto;
    }
    .line :global(.line-description) {
      grid-column: 1 / -1;
      grid-row: 2;
    }
    .line-remove {
      grid-column: -2;
    }
    .line :global(.line-unit) {
      grid-column: 1;
      grid-row: 3;
    }
    .line :global(.line-rate) {
      grid-column: 2 / -1;
      grid-row: 3;
    }
    .line :global(.line-pkwiu) {
      grid-column: 1 / -1;
      grid-row: 4;
    }
    /* The same order as on a wide screen: PKWiU and unit, then VAT rate and ryczałt rate. */
    .line.vat :global(.line-pkwiu) {
      grid-column: 1;
      grid-row: 3;
    }
    .line.vat :global(.line-unit) {
      grid-column: 2 / -1;
      grid-row: 3;
    }
    .line.vat :global(.line-vat) {
      grid-column: 1;
      grid-row: 4;
    }
    .line.vat :global(.line-rate) {
      grid-column: 2 / -1;
      grid-row: 4;
    }
  }
</style>
