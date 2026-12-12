<script lang="ts">
  import { untrack } from 'svelte';
  import { Checkbox, Field, FormModal, Input, Select } from '@minot/ui';
  import { createDraft } from '@minot/ui/ui/draft.svelte';
  import { notifySuccess } from '@minot/ui/stores/notices';
  import {
    replaceLedgerRoutes,
    type LedgerRouteInput,
    type LedgerRoutesView,
    type LedgerSettingsRow,
    type LedgerTakes,
    type Tag,
  } from '$lib/money/api';
  import { fieldError } from '$lib/money/categories';

  /**
   * What one ledger takes from imports, edited in a dialog: the Ledgers card
   * and the ledger's own page open the same one.
   *
   * The route list is written whole, so a save sends every stored route back
   * with this ledger's replaced. While nothing routes, the first ledger takes
   * everything by default; a first route written for another ledger writes
   * that default down too, or it would stop taking anything the moment the
   * other ledger started. `books_from` goes out only for this ledger and only
   * when it changed: a route sent without it keeps the stored one.
   */
  interface Props {
    ledger: LedgerSettingsRow;
    routesView: LedgerRoutesView | null;
    tags: Tag[];
    onSaved: (view: LedgerRoutesView) => void | Promise<void>;
    onCancel: () => void;
  }

  let { ledger, routesView, tags, onSaved, onCancel }: Props = $props();

  const NOTICE = { key: 'money:ledgers' };

  const key = untrack(() => ledger.name.toLowerCase());
  const stored = untrack(() => routesView?.routes.find((r) => r.ledger === key) ?? null);
  const storedBooksFrom = stored?.books_from ?? null;

  let open = $state(true);
  let errors: Record<string, string> = $state({});
  const draft = createDraft(
    untrack(() => ({
      takes: ledger.takes as LedgerTakes,
      tag: ledger.tag,
      default_contra: ledger.default_contra,
      hold_model_routing: ledger.hold_model_routing,
      books_from: storedBooksFrom ?? '',
    })),
  );

  const takesOptions = [
    { value: 'all', label: 'Everything' },
    { value: 'tagged', label: 'Transactions with a tag' },
    { value: 'none', label: 'Nothing' },
  ];

  const tagOptions = $derived.by(() => {
    const names = tags.map((t) => t.name);
    const current = draft.value.tag;
    if (current && !names.includes(current)) names.push(current);
    return names.map((name) => ({ value: name, label: `#${name}` }));
  });

  /** The stored routes as the PUT takes them, each keeping its own cutover. */
  function storedRoutes(): LedgerRouteInput[] {
    return (routesView?.routes ?? []).map((r) => ({
      ledger: r.ledger,
      takes: r.takes,
      tag: r.tag,
      default_contra: r.default_contra,
      hold_model_routing: r.hold_model_routing,
    }));
  }

  async function save() {
    errors = {};
    const value = draft.value;
    const defaultRoute = routesView?.default_route ?? null;
    const routes = storedRoutes().filter((r) => r.ledger !== key);
    if (defaultRoute && defaultRoute.ledger !== key) {
      routes.push({
        ledger: defaultRoute.ledger,
        takes: defaultRoute.takes,
        tag: defaultRoute.tag,
        default_contra: defaultRoute.default_contra,
        hold_model_routing: defaultRoute.hold_model_routing,
      });
    }
    if (value.takes !== 'none') {
      const route: LedgerRouteInput = {
        ledger: key,
        takes: value.takes,
        tag: value.takes === 'tagged' ? value.tag : '',
        default_contra: value.default_contra.trim(),
        hold_model_routing: value.hold_model_routing,
      };
      const booksFrom = value.books_from || null;
      if (booksFrom !== storedBooksFrom) route.books_from = booksFrom;
      routes.push(route);
    }
    let view: LedgerRoutesView;
    try {
      view = await replaceLedgerRoutes(routes);
    } catch (e) {
      const refusal = fieldError(e);
      if (refusal) {
        const field = refusal.field.split('.').pop() ?? refusal.field;
        errors = { [field]: refusal.message };
        return false;
      }
      throw e;
    }
    notifySuccess(`Saved what ${ledger.name} takes from imports`, NOTICE);
    await onSaved(view);
  }
</script>

<FormModal
  bind:open
  title="Edit {ledger.name}"
  description="What this ledger takes from a transaction import."
  width="440px"
  canSubmit={draft.dirty &&
    (draft.value.takes !== 'tagged' || (!!draft.value.tag && !!draft.value.default_contra.trim()))}
  onSubmit={save}
  {onCancel}
>
  <div class="vstack" style:--vstack-gap="var(--space-2)">
    <Field label="Takes" error={errors.takes}>
      <Select bind:value={draft.value.takes} options={takesOptions} fullWidth />
    </Field>
    {#if draft.value.takes === 'tagged'}
      <Field
        label="Tag"
        error={errors.tag}
        description={tagOptions.length === 0 ? 'Create a tag under Categories first.' : undefined}
      >
        <Select
          bind:value={draft.value.tag}
          options={tagOptions}
          placeholder="Pick a tag"
          fullWidth
        />
      </Field>
    {/if}
    {#if draft.value.takes !== 'none'}
      <Field
        label="Default contra account"
        error={errors.default_contra}
        optional={draft.value.takes !== 'tagged'}
        description="Where the other side books when an import account names no account for this ledger."
      >
        <Input
          bind:value={draft.value.default_contra}
          monospace
          autocomplete="off"
          placeholder="Equity:Owner-Contributions"
          invalid={!!errors.default_contra}
        />
      </Field>
      <Field
        label="Books from"
        optional
        error={errors.books_from}
        description="An imported row dated before it is held for review just before the date and left out before that, unless you book it into this ledger yourself."
      >
        <Input type="date" bind:value={draft.value.books_from} invalid={!!errors.books_from} />
      </Field>
    {/if}
    {#if stored?.adopts_profile}
      <p class="caption adopts">
        Adopts the Monarch profile {stored.adopts_profile}: entries it booked stay in this ledger as
        they are, and the store never writes them again.
      </p>
    {/if}
    {#if draft.value.takes === 'tagged'}
      <Checkbox
        bind:checked={draft.value.hold_model_routing}
        label="Hold a tag the classifier added until I accept it"
        description="A tag from one of your rules always books at once."
      />
    {/if}
  </div>
</FormModal>

<style>
  .adopts {
    margin: 0;
  }
</style>
