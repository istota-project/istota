<script lang="ts">
  import { onDestroy, tick, untrack } from 'svelte';
  import {
    Alert,
    Badge,
    Button,
    Checkbox,
    Field,
    FormModal,
    Input,
    MultiSelect,
    type SelectOption,
  } from '@minot/ui';
  import { createDraft } from '@minot/ui/ui/draft.svelte';
  import { debounce } from '@minot/ui/ui/debounce';
  import { latest } from '@minot/ui/ui/latest';
  import { notifyError, notifySuccess, notifyWarning } from '@minot/ui/stores/notices';
  import {
    bookImportedInto,
    createCategory,
    previewImportedTransaction,
    reclassifyImportedTransaction,
    type BookingState,
    type Category,
    type CategoryInput,
    type ImportedTransaction,
    type ReclassifyInput,
    type ReclassifyPreview,
    type Tag,
  } from '$lib/money/api';
  import { fieldError, groupNames } from '$lib/money/categories';
  import { currencySuffix } from '$lib/money/currency';
  import { heldReasonText } from '$lib/money/review';
  import {
    businessShare,
    formToParts,
    newSplit,
    partsToForm,
    unsignedAmount,
    type SplitPartForm,
  } from '$lib/money/splits';
  import CategoryForm from './CategoryForm.svelte';
  import CategoryPicker from './CategoryPicker.svelte';
  import SplitPartsEditor from './SplitPartsEditor.svelte';

  /**
   * Change one imported transaction's classification: payee, category, tags,
   * notes, and which ledgers it is kept out of. Under the fields, each ledger's
   * entry as the change would leave it, read from the server 300 ms after the
   * last edit and written nowhere. Saving sends only the fields that changed;
   * the server marks the row as the user's and brings every ledger into line.
   *
   * A ledger whose entry the old Monarch sync booked, or that the row is held
   * or excluded from, shows that read-only: a reclassify changes none of them.
   * "Book into" on a held or excluded ledger writes at once, apart from Save.
   *
   * Shared by the Review page and the transactions list's "Classify…" item. It
   * is a dialog: minot has no side drawer, and the name is the spec's.
   *
   * With `onMakeRule`, a second button saves the change and hands the saved row
   * on, so the caller can open "Always do this" with it (`RuleFromRow`).
   *
   * Split divides the transaction into parts, each booked with its own
   * category, tags and ledgers (`SplitPartsEditor`); the preview then shows
   * each ledger's share. With `businessTag`, "Business share" fills a split of
   * N% carrying that tag and the rest.
   */
  interface Props {
    transaction: ImportedTransaction;
    categories: Category[];
    tags: Tag[];
    /** The ledgers the user can book into, as configured. */
    ledgers: string[];
    /** The tax ledger's route tag when it takes tagged transactions (`taxLedgerTag`). */
    businessTag?: string | null;
    onSaved: (transaction: ImportedTransaction) => void;
    onCancel: () => void;
    onCategoryCreated?: (category: Category) => void;
    /** After Book into wrote: the row as it is now. The dialog stays open. */
    onBooked?: (transaction: ImportedTransaction) => void;
    /**
     * After "Make a rule…": the row, and whether the pending edits were saved
     * first. The dialog is closed.
     */
    onMakeRule?: (transaction: ImportedTransaction, saved: boolean) => void;
  }

  let {
    transaction,
    categories,
    tags,
    ledgers,
    businessTag = null,
    onSaved,
    onCancel,
    onCategoryCreated,
    onBooked,
    onMakeRule,
  }: Props = $props();

  const PREVIEW_DELAY_MS = 300;
  const NOTICE = { key: 'money:classify' };

  interface ClassifyForm {
    payee: string;
    category_id: number | null;
    tags: string[];
    notes: string;
    skip: boolean;
    skip_ledgers: string[];
    splits: SplitPartForm[];
  }

  const row = untrack(() => transaction);
  // An empty Payee books the source's payee, else the description
  // (`intake._build_entry`'s order), so that is what the field shows.
  const draft = createDraft<ClassifyForm>({
    payee: row.payee ?? '',
    category_id: row.category_id,
    tags: [...row.tags],
    notes: row.notes ?? '',
    skip: row.skip,
    skip_ledgers: [...row.skip_ledgers].sort(),
    splits: partsToForm(row.splits ?? []),
  });

  let open = $state(true);

  // Where the transaction is now, apart from what saving would do: a Book
  // into replaces it with the row the server answers.
  let bookings = $state(row.bookings.filter((b) => b.state !== 'removed'));
  const PRESENT_LABEL: Record<Exclude<BookingState, 'removed'>, string> = {
    booked: 'booked',
    held: 'held',
    excluded: 'left out',
    legacy: 'old Monarch sync',
    diverged: 'edited by hand',
  };
  const PRESENT_VARIANT = {
    booked: 'success',
    held: 'warn',
    excluded: 'neutral',
    legacy: 'neutral',
    diverged: 'warn',
  } as const;
  let localCategories: Category[] = $state(untrack(() => [...categories]));
  // The category "New category…" fills once saved: the row's, or a split part's.
  let creatingFor: 'row' | number | null = $state(null);
  let splitEditor: SplitPartsEditor | undefined = $state();
  let errors: Record<string, string> = $state({});
  let preview: ReclassifyPreview | null = $state(null);
  let previewFailed = $state(false);
  let booking: string | null = $state(null);
  let savingForRule = $state(false);
  let formError = $state('');
  const previews = latest();

  const tagOptions = $derived.by((): SelectOption[] =>
    tags
      .filter((t) => !t.archived || draft.value.tags.includes(t.name))
      .map((t) => ({
        value: t.name,
        label: `#${t.name}`,
        description: t.description || undefined,
      })),
  );

  // Every ledger the user has, plus any the row is already booked into.
  const ledgerNames = $derived.by(() => {
    const names = ledgers.map((l) => l.toLowerCase());
    for (const b of row.bookings) {
      if (!names.includes(b.ledger)) names.push(b.ledger);
    }
    return names;
  });

  function changes(): ReclassifyInput {
    const diff = draft.changed();
    const out: ReclassifyInput = {};
    if ('payee' in diff) out.payee = draft.value.payee.trim() || null;
    if ('category_id' in diff) out.category_id = draft.value.category_id;
    if ('tags' in diff) out.tags = draft.value.tags;
    if ('notes' in diff) out.notes = draft.value.notes.trim() || null;
    if ('skip' in diff) out.skip = draft.value.skip;
    if ('skip_ledgers' in diff) out.skip_ledgers = draft.value.skip_ledgers;
    if ('splits' in diff) out.splits = formToParts(draft.value.splits);
    return out;
  }

  const changeBody = $derived(JSON.stringify(changes()));
  const schedulePreview = debounce((body: string) => void runPreview(body), PREVIEW_DELAY_MS);

  onDestroy(() => {
    schedulePreview.cancel();
    previews.dispose();
  });

  $effect(() => {
    const body = changeBody;
    untrack(() => schedulePreview(body));
  });

  async function runPreview(body: string) {
    const current = previews.next();
    try {
      const resp = await previewImportedTransaction(row.id, JSON.parse(body));
      if (!current()) return;
      preview = resp;
      previewFailed = false;
    } catch (e) {
      if (!current()) return;
      preview = null;
      // A field the server refuses is reported beside it when saving; the
      // preview just says it cannot show the result yet.
      previewFailed = true;
      if (!fieldError(e)) {
        notifyError(e instanceof Error ? e.message : 'The preview failed', {
          key: 'money:classify-preview',
        });
      }
    }
  }

  async function saveCategory(input: CategoryInput) {
    const resp = await createCategory(input);
    localCategories = [...localCategories, resp.category];
    if (typeof creatingFor === 'number') {
      const part = draft.value.splits[creatingFor];
      if (part) part.category_id = resp.category.id;
    } else {
      draft.value.category_id = resp.category.id;
    }
    creatingFor = null;
    onCategoryCreated?.(resp.category);
  }

  function startSplit() {
    draft.value.splits = newSplit();
    void focusFirstShare();
  }

  function fillBusinessShare() {
    if (!businessTag) return;
    draft.value.splits = businessShare(businessTag);
    void focusFirstShare();
  }

  async function focusFirstShare() {
    await tick();
    splitEditor?.focusShare(0);
  }

  // Server paths for a split's parts start with `splits`; the editor shows them.
  function isFormField(field: string): boolean {
    return field in draft.value || field.startsWith('splits');
  }

  const split = $derived(draft.value.splits.length > 0);

  // A ledger no part of the split reaches gets no entry and is named nowhere
  // else in the preview, so the preview says so.
  const noEntryIn = $derived.by(() => {
    if (!preview || !split) return [];
    const named = new Set([
      ...preview.ledgers.map((l) => l.ledger),
      ...preview.removed_from,
      ...preview.archived,
      ...preview.missing,
    ]);
    return ledgerNames.filter((l) => !named.has(l));
  });

  function setLedgerSkipped(ledger: string, skipped: boolean) {
    const rest = draft.value.skip_ledgers.filter((l) => l !== ledger);
    draft.value.skip_ledgers = skipped ? [...rest, ledger].sort() : rest;
  }

  async function bookInto(ledger: string) {
    booking = ledger;
    try {
      const resp = await bookImportedInto(row.id, ledger);
      const failed = Object.keys(resp.booking.failed);
      if (failed.length > 0) {
        notifyWarning(
          `${failed.join(', ')} refused the entry; it is written again on the import's Retry booking.`,
          NOTICE,
        );
      } else {
        notifySuccess(`Booked into ${ledger}`, NOTICE);
      }
      const updated = resp.transactions.find((t) => t.id === row.id);
      if (updated) {
        bookings = updated.bookings.filter((b) => b.state !== 'removed');
        onBooked?.(updated);
      }
      await runPreview(changeBody);
    } catch (e) {
      notifyError(e instanceof Error ? e.message : `Could not book it into ${ledger}`, NOTICE);
    } finally {
      booking = null;
    }
  }

  /** The row as saved, or false for a refusal shown beside its field. */
  async function save(): Promise<ImportedTransaction | false> {
    errors = {};
    formError = '';
    try {
      const resp = await reclassifyImportedTransaction(row.id, changes());
      const failed = Object.keys(resp.booking.failed);
      if (failed.length > 0) {
        notifyWarning(
          `${failed.join(', ')} refused the change; the classification is saved and the import's Retry booking writes it again.`,
          NOTICE,
        );
      }
      return resp.transaction;
    } catch (e) {
      const refusal = fieldError(e);
      if (refusal && isFormField(refusal.field)) {
        errors = { [refusal.field]: refusal.message };
        return false;
      }
      throw e;
    }
  }

  // FormModal keeps its own pending state; this one disables the rule button too.
  let submitting = $state(false);

  async function submit() {
    submitting = true;
    try {
      const saved = await save();
      if (saved === false) return false;
      onSaved(saved);
    } finally {
      submitting = false;
    }
  }

  // Nothing to save means the rule is drawn from the row as it is.
  async function saveAndMakeRule() {
    if (!onMakeRule) return;
    if (!draft.dirty) {
      open = false;
      onMakeRule(row, false);
      return;
    }
    savingForRule = true;
    try {
      const saved = await save();
      if (saved === false) return;
      open = false;
      onMakeRule(saved, true);
    } catch (e) {
      formError = e instanceof Error ? e.message : 'Could not save the classification';
    } finally {
      savingForRule = false;
    }
  }

  const ACTION_LABEL = {
    append: 'new entry',
    replace: 'rewritten',
    diverged: 'edited by hand',
    legacy: 'old Monarch sync',
    held: 'held',
    excluded: 'left out',
  };
  const ACTION_VARIANT = {
    append: 'success',
    replace: 'info',
    diverged: 'warn',
    legacy: 'neutral',
    held: 'warn',
    excluded: 'neutral',
  } as const;
</script>

<FormModal
  bind:open
  title="Classify transaction"
  description="{row.date} · {row.description} · {row.amount}{currencySuffix(row.currency) ?? ''}"
  width="640px"
  submitLabel="Save"
  canSubmit={draft.dirty}
  busy={savingForRule}
  error={formError}
  onSubmit={submit}
  {onCancel}
  extraActions={onMakeRule && draft.value.category_id !== null ? ruleAction : undefined}
>
  <div class="vstack classify" style:--vstack-gap="var(--space-3)">
    <div class="hstack wrap present" role="group" aria-label="In ledgers">
      <span class="caption">In ledgers</span>
      {#each bookings as b (b.ledger)}
        <Badge
          size="sm"
          tone="subtle"
          uppercase={false}
          variant={PRESENT_VARIANT[b.state as Exclude<BookingState, 'removed'>]}
          >{b.ledger}: {PRESENT_LABEL[b.state as Exclude<BookingState, 'removed'>]}</Badge
        >
      {:else}
        <span class="caption">none</span>
      {/each}
    </div>

    {#if row.model?.reason}
      <div class="vstack model-reason" role="group" aria-label="Classifier">
        <span class="caption">Classifier</span>
        <p class="description">{row.model.reason}</p>
      </div>
    {/if}

    <Field label="Payee" optional wide error={errors.payee}>
      <Input
        bind:value={draft.value.payee}
        autocomplete="off"
        placeholder={row.src_payee || row.description}
        invalid={!!errors.payee}
      />
    </Field>

    <Field label="Category" optional wide error={errors.category_id}>
      <div class="fill">
        <CategoryPicker
          categories={localCategories}
          selectedId={draft.value.category_id}
          invalid={!!errors.category_id}
          onChange={(id) => (draft.value.category_id = id)}
          onNew={() => (creatingFor = 'row')}
        />
      </div>
    </Field>

    {#if split}
      <section class="split" aria-labelledby="classify-split">
        <div class="hstack wrap split-head">
          <h3 class="title-card" id="classify-split">Split</h3>
          <div class="hstack split-actions">
            {#if businessTag}
              <Button size="sm" variant="secondary" onclick={fillBusinessShare}
                >Business share</Button
              >
            {/if}
            <Button
              size="sm"
              variant="secondary"
              onclick={() => {
                draft.value.splits = [];
              }}>Remove split</Button
            >
          </div>
        </div>
        <p class="caption">
          Each part books its share of {unsignedAmount(row.amount)}. A part with no category takes
          the transaction's, and its tags add to the transaction's.
        </p>
        <SplitPartsEditor
          bind:this={splitEditor}
          bind:parts={draft.value.splits}
          categories={localCategories}
          {tagOptions}
          ledgers={ledgerNames}
          amount={row.amount}
          {errors}
          onNewCategory={(i) => (creatingFor = i)}
        />
      </section>
    {:else}
      <div class="hstack wrap split-actions">
        <Button size="sm" variant="secondary" onclick={startSplit}>Split</Button>
        {#if businessTag}
          <Button size="sm" variant="secondary" onclick={fillBusinessShare}>Business share</Button>
        {/if}
      </div>
    {/if}

    <Field
      label="Tags"
      optional
      wide
      error={errors.tags}
      hint="A ledger that takes a tag books the transaction when it carries that tag."
    >
      <MultiSelect
        bind:value={draft.value.tags}
        options={tagOptions}
        placeholder="Add a tag"
        chips="below"
      />
    </Field>

    <Field
      label="Notes"
      optional
      wide
      error={errors.notes}
      description="Written as the entry's narration."
    >
      <Input bind:value={draft.value.notes} autocomplete="off" invalid={!!errors.notes} />
    </Field>

    <Field label="Ledgers" wide error={errors.skip ?? errors.skip_ledgers}>
      <div class="vstack" style:--vstack-gap="var(--space-2)">
        <Checkbox bind:checked={draft.value.skip} label="Don't book this anywhere" />
        {#if !draft.value.skip}
          {#each ledgerNames as ledger (ledger)}
            <Checkbox
              checked={draft.value.skip_ledgers.includes(ledger)}
              onchange={(checked) => setLedgerSkipped(ledger, checked)}
              label="Don't book in {ledger}"
            />
          {/each}
        {/if}
      </div>
    </Field>

    <section class="result" aria-labelledby="classify-result" role="status">
      <h3 class="title-card" id="classify-result">Entries after saving</h3>
      {#if previewFailed}
        <p class="caption">The entries show once the fields above are complete.</p>
      {:else if !preview}
        <p class="caption">Working out the entries…</p>
      {:else}
        {#if preview.waiting_duplicate}
          <Alert appearance="inline" variant="warn">
            This may duplicate a transaction already booked. It is booked nowhere until you book or
            discard it in Review.
          </Alert>
        {/if}
        {#each preview.ledgers as entry (entry.ledger)}
          <div class="entry">
            <div class="hstack entry-head">
              <span class="title-card">{entry.ledger}</span>
              <Badge
                size="sm"
                tone="subtle"
                uppercase={false}
                variant={ACTION_VARIANT[entry.action]}>{ACTION_LABEL[entry.action]}</Badge
              >
            </div>
            {#if entry.action === 'diverged'}
              <p class="caption">
                The entry in this ledger was edited by hand, so saving leaves it as it is.
              </p>
            {:else if entry.action === 'legacy'}
              <p class="caption">
                Booked by the old Monarch sync{entry.posting_account
                  ? ` to ${entry.posting_account}`
                  : ''}. Saving leaves it as it is; change it in the ledger.
              </p>
            {:else if entry.action === 'excluded' || entry.action === 'held'}
              <div class="hstack wrap release">
                <p class="caption">
                  {#if entry.action === 'excluded'}
                    Before {entry.ledger}'s cutover, so it is left out there. Saving does not change
                    that.
                  {:else}
                    Held: {heldReasonText(entry.reason, entry.ledger)}. Saving does not book it
                    there.
                  {/if}
                </p>
                <!-- Book into acts on the row as saved; with edits pending it waits for Save. -->
                {#if !draft.dirty}
                  <Button
                    size="sm"
                    variant="secondary"
                    loading={booking === entry.ledger}
                    loadingLabel="Booking…"
                    disabled={booking !== null}
                    onclick={() => bookInto(entry.ledger)}>Book into {entry.ledger}</Button
                  >
                {/if}
              </div>
            {:else if entry.entry}
              <pre class="mono entry-text">{entry.entry}</pre>
            {/if}
          </div>
        {/each}
        {#if preview.removed_from.length > 0}
          <p class="caption">Removed from {preview.removed_from.join(', ')}.</p>
        {/if}
        {#if preview.archived.length > 0}
          <p class="caption">Not booked in archived {preview.archived.join(', ')}.</p>
        {/if}
        {#if preview.missing.length > 0}
          <p class="caption">
            Not booked in {preview.missing.join(', ')}: no such ledger any more.
          </p>
        {/if}
        {#if noEntryIn.length > 0 && preview.ledgers.length > 0}
          <p class="caption">
            No entry in {noEntryIn.join(', ')}: no part of the split goes there.
          </p>
        {/if}
        {#if preview.ledgers.length === 0 && !preview.waiting_duplicate}
          <p class="caption">Booked in no ledger.</p>
        {/if}
      {/if}
    </section>
  </div>
</FormModal>

{#snippet ruleAction()}
  <Button
    variant="secondary"
    loading={savingForRule}
    loadingLabel="Saving…"
    disabled={savingForRule || submitting || booking !== null}
    onclick={() => void saveAndMakeRule()}
    >{draft.dirty ? 'Save and make a rule…' : 'Make a rule…'}</Button
  >
{/snippet}

{#if creatingFor !== null}
  <CategoryForm
    category={null}
    groups={groupNames(localCategories)}
    {ledgers}
    onSave={saveCategory}
    onCancel={() => (creatingFor = null)}
  />
{/if}

<style>
  /* minot caps a full-width Select at 26.4rem; here it ends with the inputs. */
  .fill :global(.ui-select-trigger--full) {
    max-width: none;
  }

  .present {
    --hstack-gap: var(--space-2);
  }

  .split-actions {
    --hstack-gap: var(--space-2);
  }

  .split {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
  }

  .split p {
    margin: 0;
  }

  .split-head {
    justify-content: space-between;
    --hstack-gap: var(--space-2);
  }

  .model-reason {
    --vstack-gap: var(--space-1);
  }

  .model-reason p {
    margin: 0;
    max-width: none;
  }

  .result {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
    border-top: 1px solid var(--border-subtle);
    padding-top: var(--space-3);
  }

  .result p {
    margin: 0;
  }

  .entry {
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
  }

  .entry-head {
    --hstack-gap: var(--space-2);
  }

  .release {
    justify-content: space-between;
  }

  .entry-text {
    margin: 0;
    padding: var(--space-2);
    font-size: var(--text-xs);
    background: var(--surface-base);
    border-radius: var(--radius-sm);
    white-space: pre-wrap;
    overflow-wrap: anywhere;
  }
</style>
