<script lang="ts">
  import {
    createInvoice,
    type ClientRow,
    type CreateInvoiceResponse,
    type EntityRow,
    type ManualInvoiceItem,
    type ServiceRow,
  } from '$lib/money/api';
  import { RYCZALT_RATE_OPTIONS, pkwiuError } from '$lib/money/vatOptions';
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
    <div class="line">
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
        <IconButton label="Remove line {i + 1}" onclick={() => removeLine(line.id)} icon={X} />
      {/if}
    </div>
    {#if polish && wants === 'amount'}
      {@const pkwiuProblem = pkwiuError(line.pkwiu)}
      <div class="line-tax">
        <Field label="Unit">
          <Input bind:value={line.unit} placeholder="szt." />
        </Field>
        <Field label="PKWiU" error={pkwiuProblem}>
          <Input
            bind:value={line.pkwiu}
            placeholder="Optional"
            monospace
            invalid={!!pkwiuProblem}
            autocomplete="off"
          />
        </Field>
        <Field label="Ryczałt rate">
          <Select
            bind:value={line.ryczaltRate}
            options={RYCZALT_RATE_OPTIONS}
            fullWidth
            ariaLabel="Ryczałt rate, line {i + 1}"
          />
        </Field>
      </div>
    {/if}
  {/each}
  <div class="add-line">
    <Button variant="secondary" size="sm" onclick={addLine}>Add line</Button>
  </div>

  {#if polish}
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
    grid-template-columns: 8rem 6rem minmax(0, 1fr) auto;
    gap: var(--space-2);
    align-items: end;
    margin-top: var(--space-2);
  }

  .line-tax {
    display: grid;
    grid-template-columns: 8rem minmax(0, 1fr) 8rem;
    gap: var(--space-2);
    align-items: start;
    margin-top: var(--space-2);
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
      grid-template-columns: 1fr 1fr auto;
    }
    .line :global(.line-description) {
      grid-column: 1 / -1;
      grid-row: 2;
    }
    .line-tax {
      grid-template-columns: 1fr 1fr;
    }
  }
</style>
