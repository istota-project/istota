<script lang="ts">
  import { onDestroy, onMount, untrack } from 'svelte';
  import {
    AutocompleteInput,
    Button,
    Checkbox,
    Chip,
    Disclosure,
    Field,
    FormModal,
    IconButton,
    Input,
    Select,
    SignedValue,
    TextArea,
    Timestamp,
    ToggleGroup,
    type SelectOption,
  } from '@minot/ui';
  import { X } from '@lucide/svelte';
  import { debounce } from '@minot/ui/ui/debounce';
  import { latest } from '@minot/ui/ui/latest';
  import { notifyError } from '@minot/ui/stores/notices';
  import {
    ApiError,
    createCategory,
    createTransactionRule,
    getAccounts,
    getLedgerRoutes,
    getTransactionRuleCoverage,
    previewTransactionRule,
    updateTransactionRule,
    type Category,
    type CategoryInput,
    type CategoryKind,
    type RulePreview,
    type Tag,
    type TransactionRule,
  } from '$lib/money/api';
  import { fieldError, groupNames } from '$lib/money/categories';
  import {
    FIELD_OPTIONS,
    KEYWORD_OP_OPTIONS,
    OPS_BY_FIELD,
    emptyConditionRow,
    emptyForm,
    errorKey,
    formToRule,
    hasRuleSettings,
    householdLedger,
    isIntegerText,
    isRuleSettingKey,
    ledgersInRules,
    opOptions,
    previewConditions,
    ruleToForm,
    type EffectKind,
    type RuleForm,
  } from '$lib/money/rules';
  import { ledgerScopeOptions, sourceScopeOptions } from '$lib/money/ruleScopes';
  import CategoryForm from './CategoryForm.svelte';
  import CategoryPicker from './CategoryPicker.svelte';

  /**
   * Add or edit one transaction rule, in two parts: "When a transaction
   * matches" holds what the rule looks at, "Then" what it changes. The rule's
   * own settings sit under them, collapsed unless they differ from a new
   * rule's. A rule written by the CLI or the migration opens with nothing
   * dropped (`ruleToForm` / `formToRule`), and the editor sends the whole rule
   * on save, since an update replaces it.
   *
   * The preview at the bottom runs the unsaved conditions over recent
   * imports, 300 ms after the last edit. A refusal naming a field is shown
   * beside it; any other is the dialog's form error.
   */
  interface Props {
    /** The rule to edit, or to copy when `mode` is `new`; null for a blank rule. */
    rule: TransactionRule | null;
    mode: 'new' | 'edit';
    categories: Category[];
    tags: Tag[];
    /** Configured ledger names, as configured. */
    ledgers: string[];
    /** Every rule, for the sources and ledgers already in use. */
    rules: TransactionRule[];
    onSaved: (rule: TransactionRule) => void;
    onCancel: () => void;
    onCategoryCreated?: (category: Category) => void;
  }

  let {
    rule,
    mode,
    categories,
    tags,
    ledgers,
    rules,
    onSaved,
    onCancel,
    onCategoryCreated,
  }: Props = $props();

  const TAG_RE = /^[a-z0-9][a-z0-9\-_/.]{0,63}$/;
  const PREVIEW_DELAY_MS = 300;

  const ruleId = untrack(() => (mode === 'edit' && rule ? rule.id : null));

  let open = $state(true);
  let localCategories: Category[] = $state(untrack(() => [...categories]));
  let form: RuleForm = $state(
    untrack(() => (rule ? ruleToForm(rule, categories, ledgers) : emptyForm())),
  );
  let errors: Record<string, string> = $state({});
  let settingsOpen = $state(untrack(() => hasRuleSettings(form)));
  let tagDraft = $state('');
  let creatingCategory = $state(false);
  let accountSuggestions: string[] = $state([]);
  /** The household ledger's accounts, for a `ledger_account` condition; loaded on first use. */
  let ledgerAccounts: string[] = $state([]);
  let ledgerAccountsLoaded = false;

  let preview: RulePreview | null = $state(null);
  let previewNote = $state('');
  const previews = latest();

  const built = $derived(formToRule(form));
  const canSubmit = $derived(
    built.input.conditions.length > 0 &&
      built.input.actions.length > 0 &&
      isIntegerText(form.priority),
  );
  const KIND_FILTER = [
    { value: '', label: 'Any' },
    { value: 'expense', label: 'Expense' },
    { value: 'income', label: 'Income' },
    { value: 'transfer', label: 'Transfer' },
  ];
  const DIRECTION_OPTIONS: SelectOption[] = [
    { value: '', label: 'Any direction' },
    { value: 'debit', label: 'Expense' },
    { value: 'credit', label: 'Income' },
  ];
  const EFFECT_OPTIONS: SelectOption[] = [
    { value: 'skip', label: 'Don’t import' },
    { value: 'posting', label: 'Post to' },
    { value: 'contra', label: 'Contra account' },
  ];

  const sourceOptions = $derived(sourceScopeOptions(rules, { keep: form.source }));
  const ruleLedgers = $derived(ledgersInRules(rules));

  function effectLedgerOptions(ledger: string): SelectOption[] {
    return ledgerScopeOptions(ledgers, ruleLedgers, { keep: ledger, anyLabel: 'Every ledger' });
  }

  const tagSuggestions = $derived.by(() => {
    const draft = tagDraft.trim().toLowerCase().replace(/^#/, '');
    return tags
      .filter((t) => !t.archived && !form.tags.includes(t.name))
      .filter((t) => !draft || t.name.includes(draft))
      .slice(0, 8);
  });

  async function loadLedgerAccounts() {
    if (ledgerAccountsLoaded) return;
    ledgerAccountsLoaded = true;
    try {
      const household = householdLedger(await getLedgerRoutes());
      if (!household) return;
      const resp = await getAccounts({ ledger: household });
      ledgerAccounts = resp.accounts.map((a) => a.account).sort();
    } catch {
      // Suggestions only; the field takes typed text either way.
      ledgerAccounts = [];
    }
  }

  onMount(async () => {
    if (form.more.some((row) => row.field === 'ledger_account')) void loadLedgerAccounts();
    try {
      const coverage = await getTransactionRuleCoverage({ field: 'account', limit: 200 });
      accountSuggestions = coverage.values.map((v) => v.value);
    } catch {
      // Suggestions only; the field takes typed text either way.
      accountSuggestions = [];
    }
  });

  const schedulePreview = debounce((body: string) => runPreview(body), PREVIEW_DELAY_MS);

  onDestroy(() => {
    schedulePreview.cancel();
    previews.dispose();
  });

  const previewBody = $derived(
    JSON.stringify({ source: form.source, conditions: previewConditions(form) }),
  );

  $effect(() => {
    const body = previewBody;
    untrack(() => {
      if (JSON.parse(body).conditions.length === 0) {
        schedulePreview.cancel();
        previews.invalidate();
        preview = null;
        previewNote = '';
        return;
      }
      schedulePreview(body);
    });
  });

  async function runPreview(body: string) {
    const current = previews.next();
    try {
      const result = await previewTransactionRule(JSON.parse(body));
      if (!current()) return;
      preview = result;
      previewNote = '';
    } catch (e) {
      if (!current()) return;
      preview = null;
      if (e instanceof ApiError && e.status === 400) {
        previewNote = 'The preview runs once the conditions are complete.';
      } else {
        previewNote = '';
        notifyError(e instanceof Error ? e.message : 'The preview failed', {
          key: 'money:rule-preview',
        });
      }
    }
  }

  function setKind(value: string) {
    form.kind = value as '' | CategoryKind;
    const current = localCategories.find((c) => c.id === form.categoryId);
    if (current && form.kind && current.kind !== form.kind) form.categoryId = null;
  }

  async function saveCategory(input: CategoryInput) {
    const resp = await createCategory(input);
    localCategories = [...localCategories, resp.category];
    form.categoryId = resp.category.id;
    if (form.kind && form.kind !== resp.category.kind) form.kind = resp.category.kind;
    creatingCategory = false;
    onCategoryCreated?.(resp.category);
  }

  function addTag(raw: string) {
    const name = raw.trim().toLowerCase().replace(/^#/, '');
    if (!name) return;
    if (!TAG_RE.test(name)) {
      errors = { ...errors, tags: 'tags may contain letters, digits and - _ / . only' };
      return;
    }
    const { tags: _dropped, ...rest } = errors;
    errors = rest;
    if (!form.tags.includes(name)) form.tags = [...form.tags, name];
    tagDraft = '';
  }

  function removeTag(name: string) {
    form.tags = form.tags.filter((t) => t !== name);
  }

  function tagKey(e: KeyboardEvent) {
    // Enter would submit the dialog's form; here it adds the tag instead.
    if (e.key === 'Enter' || e.key === ',') {
      e.preventDefault();
      addTag(tagDraft);
    }
  }

  function setRowField(i: number, field: string) {
    const row = form.more[i];
    row.field = field;
    const ops = OPS_BY_FIELD[field] ?? [];
    if (!ops.includes(row.op)) row.op = ops[0] ?? 'contains';
    if (field === 'ledger_account') void loadLedgerAccounts();
  }

  function addCondition() {
    form.more = [...form.more, emptyConditionRow()];
  }

  function removeCondition(i: number) {
    form.more = form.more.filter((_, j) => j !== i);
  }

  function addEffect() {
    form.effects = [...form.effects, { kind: 'posting', ledger: '', account: '' }];
  }

  function removeEffect(i: number) {
    form.effects = form.effects.filter((_, j) => j !== i);
  }

  async function submit() {
    errors = {};
    if (!isIntegerText(form.priority)) {
      errors = { priority: 'Priority is a whole number.' };
      settingsOpen = true;
      return false;
    }
    const sent = formToRule(form);
    try {
      const resp =
        ruleId === null
          ? await createTransactionRule(sent.input)
          : await updateTransactionRule(ruleId, sent.input);
      onSaved(resp.rule);
    } catch (e) {
      const refusal = fieldError(e);
      if (refusal) {
        const key = errorKey(refusal.field, sent.conditionKeys, sent.actionKeys);
        if (key) {
          errors = { [key]: refusal.message };
          if (isRuleSettingKey(key)) settingsOpen = true;
          return false;
        }
      }
      throw e;
    }
  }
</script>

<FormModal
  bind:open
  title={ruleId === null ? 'New transaction rule' : 'Edit transaction rule'}
  description={ruleId === null ? undefined : `Rule ${ruleId}`}
  width="600px"
  submitLabel="Save rule"
  {canSubmit}
  onSubmit={submit}
  {onCancel}
>
  <div class="vstack" style:--vstack-gap="var(--space-4)">
    <section class="part" aria-labelledby="rule-when">
      <header class="part-header">
        <h3 class="part-title" id="rule-when">When a transaction matches</h3>
        <p class="caption">Every condition here must match. Empty ones are ignored.</p>
      </header>

      <div class="vstack" style:--vstack-gap="var(--space-3)">
        <Field
          label="Description"
          wide
          description="The original description from your bank. Case is ignored."
          error={errors.keyword}
        >
          <div class="hstack control-row line">
            <Select
              bind:value={form.keywordOp}
              options={KEYWORD_OP_OPTIONS}
              ariaLabel="Description match"
              size="md"
            />
            <div class="grow">
              <Input
                bind:value={form.keyword}
                autocomplete="off"
                aria-label="Keyword"
                invalid={!!errors.keyword}
              />
            </div>
          </div>
        </Field>

        <Field
          label="Amount"
          wide
          error={errors.amount ?? errors.direction}
          description="Compared without its sign: “over 500” on an expense means spending over $500."
        >
          <div class="hstack control-row line">
            <Select
              bind:value={form.direction}
              options={DIRECTION_OPTIONS}
              ariaLabel="Direction"
              size="md"
            />
            <Select
              bind:value={form.amountOp}
              options={opOptions('amount')}
              ariaLabel="Amount comparison"
              size="md"
            />
            {#if form.amountOp === 'between'}
              <div class="grow">
                <Input
                  bind:value={form.amountMin}
                  inputmode="decimal"
                  placeholder="0.00"
                  aria-label="Lowest amount"
                  invalid={!!errors.amount}
                />
              </div>
              <span class="muted">and</span>
              <div class="grow">
                <Input
                  bind:value={form.amountMax}
                  inputmode="decimal"
                  placeholder="0.00"
                  aria-label="Highest amount"
                  invalid={!!errors.amount}
                />
              </div>
            {:else}
              <div class="grow">
                <Input
                  bind:value={form.amountValue}
                  inputmode="decimal"
                  placeholder="0.00"
                  aria-label="Amount"
                  invalid={!!errors.amount}
                />
              </div>
            {/if}
          </div>
        </Field>

        <Field label="Account" wide error={errors.account}>
          <div class="hstack control-row line">
            <Select
              bind:value={form.accountOp}
              options={opOptions('account')}
              ariaLabel="Account comparison"
              size="md"
            />
            <div class="grow">
              <AutocompleteInput
                bind:value={form.accountValue}
                options={accountSuggestions}
                ariaLabel="Account name"
                invalid={!!errors.account}
              />
            </div>
          </div>
        </Field>

        {#each form.more as row, i (i)}
          <Field label="Condition {i + 1}" wide error={errors[`more.${i}`]}>
            <div class="hstack control-row line">
              <Select
                value={row.field}
                options={FIELD_OPTIONS}
                onValueChange={(v) => setRowField(i, v)}
                ariaLabel="Condition {i + 1} field"
                size="md"
              />
              <Select
                bind:value={row.op}
                options={opOptions(row.field)}
                ariaLabel="Condition {i + 1} comparison"
                size="md"
              />
              {#if row.field === 'amount' && row.op === 'between'}
                <div class="grow">
                  <Input
                    bind:value={row.min}
                    inputmode="decimal"
                    aria-label="Condition {i + 1} lowest"
                  />
                </div>
                <div class="grow">
                  <Input
                    bind:value={row.max}
                    inputmode="decimal"
                    aria-label="Condition {i + 1} highest"
                  />
                </div>
              {:else if row.field === 'ledger_account'}
                <div class="grow">
                  <AutocompleteInput
                    bind:value={row.value}
                    options={ledgerAccounts}
                    monospace
                    placeholder="Assets:Bank:"
                    ariaLabel="Condition {i + 1} value"
                    invalid={!!errors[`more.${i}`]}
                  />
                </div>
              {:else}
                <div class="grow">
                  <Input
                    bind:value={row.value}
                    aria-label="Condition {i + 1} value"
                    invalid={!!errors[`more.${i}`]}
                  />
                </div>
              {/if}
              <IconButton
                icon={X}
                label="Remove condition {i + 1}"
                onclick={() => removeCondition(i)}
              />
            </div>
          </Field>
        {/each}

        <div>
          <Button variant="secondary" size="sm" onclick={addCondition}>Add condition</Button>
        </div>

        <Field
          label="Source"
          wide
          error={errors.source}
          hint="Which import this rule applies to: the Monarch sync, a CSV file, or any."
        >
          <div class="fill">
            <Select bind:value={form.source} options={sourceOptions} fullWidth />
          </div>
        </Field>
      </div>
    </section>

    <section class="part part-then" aria-labelledby="rule-then">
      <header class="part-header">
        <h3 class="part-title" id="rule-then">Then</h3>
        <p class="caption">What the rule changes on a matching transaction.</p>
      </header>

      <div class="vstack" style:--vstack-gap="var(--space-3)">
        <Field label="Rename payee to" optional wide error={errors.rename}>
          <Input bind:value={form.rename} autocomplete="off" invalid={!!errors.rename} />
        </Field>

        <Field label="Category" optional wide error={errors.category}>
          <div class="vstack fill" style:--vstack-gap="var(--space-2)">
            <ToggleGroup
              options={KIND_FILTER}
              value={form.kind}
              onValueChange={(v) => setKind(String(v))}
              label="Type"
            />
            <CategoryPicker
              categories={localCategories}
              selectedId={form.categoryId}
              kind={form.kind}
              invalid={!!errors.category}
              ariaLabel="Category"
              onChange={(id) => (form.categoryId = id)}
              onNew={() => (creatingCategory = true)}
            />
          </div>
        </Field>

        <Field
          label="Add tags"
          optional
          wide
          error={errors.tags}
          hint="Press Enter to add a tag. A tag that does not exist yet is created when the rule is saved."
        >
          <div class="vstack" style:--vstack-gap="var(--space-2)">
            <Input
              bind:value={tagDraft}
              placeholder={form.tags.length > 0 ? 'Add another tag' : 'Add a tag'}
              autocomplete="off"
              aria-label="Add a tag"
              invalid={!!errors.tags}
              onkeydown={tagKey}
            />
            {#if form.tags.length > 0}
              <div class="hstack wrap chip-row">
                {#each form.tags as name (name)}
                  <Chip
                    size="xs"
                    removable
                    onremove={() => removeTag(name)}
                    removeLabel="Remove tag {name}">#{name}</Chip
                  >
                {/each}
              </div>
            {/if}
            {#if tagSuggestions.length > 0}
              <div class="hstack wrap chip-row">
                <span class="caption">Existing:</span>
                {#each tagSuggestions as tag (tag.id)}
                  <Chip
                    size="xs"
                    title={tag.description || undefined}
                    onclick={() => addTag(tag.name)}>#{tag.name}</Chip
                  >
                {/each}
              </div>
            {/if}
          </div>
        </Field>

        <Field
          label="Set notes to"
          optional
          wide
          error={errors.notes}
          description="Written as the entry's narration."
        >
          <Input bind:value={form.notes} autocomplete="off" invalid={!!errors.notes} />
        </Field>

        {#each form.effects as effect, i (i)}
          <Field
            label="Ledger effect {i + 1}"
            wide
            error={errors[`effect.${i}`]}
            hint="An account set here beats the category's account in that ledger."
          >
            <div class="hstack control-row line">
              <Select
                value={effect.kind}
                options={EFFECT_OPTIONS}
                onValueChange={(v) => (effect.kind = v as EffectKind)}
                ariaLabel="Effect {i + 1}"
                size="md"
              />
              <Select
                bind:value={effect.ledger}
                options={effectLedgerOptions(effect.ledger)}
                ariaLabel="Effect {i + 1} ledger"
                size="md"
              />
              {#if effect.kind !== 'skip'}
                <div class="grow">
                  <Input
                    bind:value={effect.account}
                    monospace
                    aria-label="Effect {i + 1} account"
                    invalid={!!errors[`effect.${i}`]}
                  />
                </div>
              {/if}
              <IconButton icon={X} label="Remove effect {i + 1}" onclick={() => removeEffect(i)} />
            </div>
          </Field>
        {/each}
        {#if form.extraActions.length > 0}
          <p class="caption">
            {form.extraActions.length} more
            {form.extraActions.length === 1 ? 'action' : 'actions'} this editor cannot show, kept as they
            are.
          </p>
        {/if}
        <div>
          <Button variant="secondary" size="sm" onclick={addEffect}>Add ledger effect</Button>
        </div>
      </div>
    </section>

    <div class="part">
      <Disclosure summary="Rule settings" bind:open={settingsOpen}>
        <div class="vstack rule-settings" style:--vstack-gap="var(--space-3)">
          <div class="priority">
            <Field label="Priority" error={errors.priority} hint="Lower numbers run first.">
              <Input
                bind:value={form.priority}
                inputmode="numeric"
                invalid={!!errors.priority || !isIntegerText(form.priority)}
              />
            </Field>
          </div>

          <Field
            label="Name"
            optional
            wide
            error={errors.name}
            description="Shown in the list instead of the generated sentence."
          >
            <Input bind:value={form.name} autocomplete="off" invalid={!!errors.name} />
          </Field>

          <Field label="Note" optional wide error={errors.note}>
            <TextArea bind:value={form.note} rows={2} />
          </Field>

          <Field label="Enabled" checkbox>
            <Checkbox bind:checked={form.enabled} />
          </Field>

          <Field
            label="Suggestion only"
            checkbox
            error={errors.hint}
            description="When it is confident, the classifier may replace this rule's category or payee and add tags. Leave off for a rule that should always win."
          >
            <Checkbox bind:checked={form.hint} />
          </Field>
        </div>
      </Disclosure>
    </div>

    <div class="preview" role="status">
      {#if built.input.conditions.length === 0}
        <p class="caption">Add a condition to see what this rule would match.</p>
      {:else if previewNote}
        <p class="caption">{previewNote}</p>
      {:else if preview && preview.scanned === 0}
        <p class="preview-line">No imported transactions to preview against yet</p>
      {:else if preview}
        <p class="preview-line">
          Matches {preview.matched} of the last {preview.scanned} imported transactions
        </p>
        {#if preview.examples.length > 0}
          <Disclosure summary="Examples">
            <ul class="list-reset examples">
              {#each preview.examples as example, i (i)}
                <li class="example">
                  <Timestamp value={example.date} />
                  <span class="example-payee truncate">{example.payee}</span>
                  <SignedValue value={example.amount} />
                  <code class="code-chip truncate">{example.posted_account ?? '—'}</code>
                </li>
              {/each}
            </ul>
          </Disclosure>
        {/if}
      {/if}
      {#if built.input.conditions.length > 0 && built.input.actions.length === 0}
        <p class="caption">Add something under Then to save the rule.</p>
      {/if}
    </div>
  </div>
</FormModal>

{#if creatingCategory}
  <CategoryForm
    category={null}
    groups={groupNames(localCategories)}
    {ledgers}
    onSave={saveCategory}
    onCancel={() => (creatingCategory = false)}
  />
{/if}

<style>
  /* The two parts are what the rule looks at and what it changes; each is a
     ruled panel with its own heading so the line between them is plain. */
  .part {
    display: flex;
    flex-direction: column;
    gap: var(--space-3);
    padding: var(--space-3);
    border: 1px solid var(--border-subtle);
    border-radius: var(--radius-md);
  }

  @media (max-width: 640px) {
    .part {
      padding: var(--space-2);
    }
  }

  .part-header {
    display: flex;
    flex-direction: column;
    gap: 2px;
  }

  .part-header p {
    margin: 0;
  }

  .part-title {
    font-size: var(--text-sm);
    color: var(--text-primary);
  }

  /* Selects keep their width and the text field takes the rest; on a narrow
     screen the text field drops to a line of its own rather than shrinking. */
  .line {
    align-items: center;
    flex-wrap: wrap;
    gap: var(--space-2);
  }

  .grow {
    flex: 1 1 8rem;
    min-width: 0;
  }

  .grow :global(.ui-input),
  .grow :global(.ui-input-box) {
    max-width: none;
  }

  .rule-settings {
    padding-top: var(--space-3);
  }

  .chip-row {
    align-items: center;
    gap: var(--space-1);
  }

  /* minot caps a full-width Select at 26.4rem; in this dialog every control in
     a row ends at one right edge. */
  .fill :global(.ui-select-trigger--full) {
    max-width: none;
  }

  .priority {
    max-width: 8rem;
  }

  .preview {
    border-top: 1px solid var(--border-subtle);
    padding-top: var(--space-3);
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
  }

  .preview p {
    margin: 0;
  }

  .preview-line {
    font-size: var(--text-sm);
    color: var(--text-primary);
  }

  .examples {
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
  }

  .example {
    display: flex;
    align-items: baseline;
    gap: var(--space-2);
    font-size: var(--text-xs);
  }

  .example-payee {
    flex: 1 1 8rem;
  }

  .example .code-chip {
    flex: 0 1 14rem;
  }
</style>
