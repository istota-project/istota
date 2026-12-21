<script lang="ts">
  import { onDestroy, onMount } from 'svelte';
  import { Alert, Badge, Button, Card, Field, Input, Select } from '@minot/ui';
  import { latest } from '@minot/ui/ui/latest';
  import {
    ApiError,
    getCategories,
    getLedgers,
    getTags,
    getTransactionRules,
    testTransactionRule,
    type Category,
    type RuleTestReport,
    type RuleTestShares,
    type RuleTraceEntry,
    type Tag,
    type TransactionRule,
  } from '$lib/money/api';
  import { fieldError } from '$lib/money/categories';
  import { describeRule, describeSplitPart, ledgersInRules, slotLabel } from '$lib/money/rules';
  import { unsignedAmount } from '$lib/money/splits';
  import { KNOWN_SOURCES, ledgerScopeOptions, sourceScopeOptions } from '$lib/money/ruleScopes';
  import RuleSentence from './RuleSentence.svelte';

  // Classify a made-up transaction and book it for one ledger, and show the
  // pass rather than only its answer: "why did this rule do nothing" is the
  // question the section exists to answer, so the trace carries one line per
  // enabled rule in scope, with the rule that held each slot it lost.
  //
  // The scope defaults rather than insisting on a pick: this writes nothing,
  // and the scope it ran for is on screen.

  const OUTCOMES: Record<string, { label: string; variant: 'success' | 'warn' | 'neutral' }> = {
    applied: { label: 'applied', variant: 'success' },
    partly_applied: { label: 'partly applied', variant: 'warn' },
    shadowed: { label: 'shadowed', variant: 'warn' },
    superseded_by_skip: { label: 'discarded', variant: 'warn' },
    no_match: { label: 'no match', variant: 'neutral' },
    not_evaluated: { label: 'not reached', variant: 'neutral' },
  };

  let ledgers: string[] = $state([]);
  let rules: TransactionRule[] = $state([]);
  let categories: Category[] = $state([]);
  let tags: Tag[] = $state([]);
  let ready = $state(false);

  let ledger = $state('');
  let source = $state(KNOWN_SOURCES[0]);
  let description = $state('');
  let payee = $state('');
  let category = $state('');
  let subcategory = $state('');
  let type = $state('');
  let account = $state('');
  let ledgerAccount = $state('');
  let notes = $state('');
  let tagText = $state('');
  let amount = $state('');

  let busy = $state(false);
  const runs = latest();
  onDestroy(() => runs.dispose());
  let error = $state('');
  let fieldErrors: Record<string, string> = $state({});
  let report: RuleTestReport | null = $state(null);

  const ledgerOptions = $derived(ledgerScopeOptions(ledgers, ledgersInRules(rules)));
  const sourceOptions = $derived(sourceScopeOptions(rules));

  onMount(async () => {
    const [ledgerResp, ruleResp, categoryResp, tagResp] = await Promise.allSettled([
      getLedgers(),
      getTransactionRules(),
      getCategories(),
      getTags(),
    ]);
    if (ledgerResp.status === 'fulfilled') {
      ledgers = ledgerResp.value;
      // '' is a legal ledger, so an empty configuration books for any ledger.
      ledger = ledgers[0] ?? '';
    }
    if (ruleResp.status === 'fulfilled') rules = ruleResp.value.rules;
    if (categoryResp.status === 'fulfilled') categories = categoryResp.value.categories;
    if (tagResp.status === 'fulfilled') tags = tagResp.value.tags;
    ready = true;
  });

  function tagList(): string[] {
    return tagText
      .split(',')
      .map((t) => t.trim())
      .filter(Boolean);
  }

  async function run() {
    const current = runs.next();
    busy = true;
    fieldErrors = {};
    try {
      const body = await testTransactionRule({
        ledger,
        source,
        description: description.trim(),
        payee: payee.trim(),
        category: category.trim(),
        subcategory: subcategory.trim(),
        type: type.trim(),
        account: account.trim(),
        ledger_account: ledgerAccount.trim(),
        notes: notes.trim(),
        tags: tagList(),
        amount: amount.trim() || '0',
      });
      if (!current()) return;
      report = body;
      error = '';
    } catch (e) {
      if (!current()) return;
      report = null;
      const refusal = fieldError(e);
      if (refusal) {
        fieldErrors = { [refusal.field]: refusal.message };
        error = '';
        return;
      }
      // Reported in the card and deliberately not also as a notice: this
      // surface has somewhere in-band to put it.
      error =
        e instanceof ApiError && e.status === 409
          ? 'Transaction rules are not in force here yet: the one-time migration has not ' +
            'completed, so imports still run the earlier rules.'
          : e instanceof Error
            ? e.message
            : 'Could not run the test';
    } finally {
      if (current()) busy = false;
    }
  }

  function outcomeOf(entry: RuleTraceEntry) {
    return OUTCOMES[entry.outcome] ?? { label: entry.outcome, variant: 'neutral' as const };
  }

  function slotNotes(entry: RuleTraceEntry): string[] {
    return entry.slots
      .filter((s) => s.outcome !== 'applied')
      .map((s) =>
        s.outcome === 'shadowed'
          ? `${slotLabel(s.slot)}: rule ${s.shadowed_by ?? '?'} already filled it`
          : s.reason === 'hint'
            ? `${slotLabel(s.slot)}: ignored, since a suggestion rule cannot split`
            : `${slotLabel(s.slot)}: not an action this release knows`,
      );
  }

  /** Configured ledgers the shares name nowhere: no part of the transaction goes there. */
  function untouched(shares: RuleTestShares): string[] {
    const named = new Set(
      [...shares.ledgers.map((l) => l.ledger), ...shares.archived, ...shares.missing].map((l) =>
        l.toLowerCase(),
      ),
    );
    return ledgers.filter((l) => !named.has(l.toLowerCase()));
  }

  function outcomeDetail(entry: RuleTraceEntry): string {
    if (entry.outcome === 'superseded_by_skip') return 'a later skip ended the pass and emptied it';
    if (entry.outcome === 'not_evaluated') return 'a skip ended the pass before this rule';
    return '';
  }
</script>

<Card title="Test a transaction">
  <p class="card-hint caption">
    A made-up transaction run through the ordered pass against the enabled rules, the same set an
    import uses, then booked for one ledger. Nothing is written.
  </p>

  {#if !ready}
    <p class="caption">Loading…</p>
  {:else}
    <div class="test-form control-row">
      <Field label="Ledger" layout="compact">
        <Select bind:value={ledger} options={ledgerOptions} fullWidth ariaLabel="Test ledger" />
      </Field>
      <Field label="Source" layout="compact">
        <Select bind:value={source} options={sourceOptions} fullWidth ariaLabel="Test source" />
      </Field>
      <Field label="Description" layout="compact" error={fieldErrors.description}>
        <Input bind:value={description} placeholder="GITHUB INC" />
      </Field>
      <Field label="Payee" layout="compact" error={fieldErrors.payee}>
        <Input bind:value={payee} />
      </Field>
      <Field
        label="Amount"
        layout="compact"
        hint="Negative for money out."
        error={fieldErrors.amount}
      >
        <Input
          bind:value={amount}
          inputmode="decimal"
          placeholder="-19.99"
          invalid={!!fieldErrors.amount}
        />
      </Field>
      <Field label="Category" layout="compact" error={fieldErrors.category}>
        <Input bind:value={category} placeholder="Software" />
      </Field>
      <Field label="Subcategory" layout="compact" error={fieldErrors.subcategory}>
        <Input bind:value={subcategory} />
      </Field>
      <Field label="Type" layout="compact" error={fieldErrors.type}>
        <Input bind:value={type} placeholder="debit" />
      </Field>
      <Field label="Account" layout="compact" error={fieldErrors.account}>
        <Input bind:value={account} placeholder="Business Checking" />
      </Field>
      <Field
        label="Ledger account"
        layout="compact"
        hint="What it books against in the household ledger."
        error={fieldErrors.ledger_account}
      >
        <Input bind:value={ledgerAccount} monospace placeholder="Assets:Bank:Checking" />
      </Field>
      <Field label="Notes" layout="compact" error={fieldErrors.notes}>
        <Input bind:value={notes} />
      </Field>
      <Field label="Tags" layout="compact" error={fieldErrors.tags}>
        <Input bind:value={tagText} placeholder="one, two" />
      </Field>
      <div class="ctl-action">
        <Button
          variant="primary"
          size="sm"
          disabled={busy}
          loading={busy}
          loadingLabel="Running…"
          onclick={run}
        >
          Run
        </Button>
      </div>
    </div>

    {#if error}
      <Alert appearance="inline" variant="danger" role="alert">{error}</Alert>
    {/if}

    {#if report}
      {@const cls = report.classification}
      <div class="result">
        <h4 class="micro-label">Classification</h4>
        {#if cls.skip}
          <p class="skip-line">
            A skip rule matched, so this transaction is not imported anywhere.
          </p>
        {:else}
          <dl class="kv">
            <dt>Payee</dt>
            <dd>
              {#if cls.payee}<em>{cls.payee}</em>{:else}<span class="muted">unchanged</span>{/if}
            </dd>
            <dt>Category</dt>
            <dd>
              {#if cls.category_label}
                {cls.category_label}
              {:else if cls.category_id !== null}
                <span class="missing">missing category {cls.category_id}</span>
              {:else}
                <span class="muted">none</span>
              {/if}
            </dd>
            <dt>Tags</dt>
            <dd>
              {#if cls.tags.length > 0}
                <span class="hstack wrap tag-row">
                  {#each cls.tags as name (name)}
                    <Badge
                      size="sm"
                      variant={tags.find((t) => t.name === name)?.color ?? 'neutral'}
                      uppercase={false}>#{name}</Badge
                    >
                  {/each}
                </span>
              {:else}
                <span class="muted">none</span>
              {/if}
            </dd>
            {#if cls.notes}
              <dt>Notes</dt>
              <dd>{cls.notes}</dd>
            {/if}
            {#if cls.skip_ledgers.length > 0}
              <dt>Not booked into</dt>
              <dd>{cls.skip_ledgers.join(', ')}</dd>
            {/if}
            {#if cls.splits && cls.splits.length > 0}
              <dt>Split</dt>
              <dd>{cls.splits.map((p) => describeSplitPart(p, categories)).join(', ')}</dd>
            {/if}
          </dl>

          <h4 class="micro-label">Booking in {ledger || 'any ledger'}</h4>
          {#if report.booking}
            <dl class="kv">
              <dt>Posting account</dt>
              <dd><code class="code-chip">{report.booking.posting}</code></dd>
              <dt>Contra account</dt>
              <dd>
                {#if report.booking.contra}
                  <code class="code-chip">{report.booking.contra}</code>
                {:else}
                  <span class="muted">the import's default account</span>
                {/if}
              </dd>
            </dl>
          {:else}
            <p class="skip-line">Skipped in this ledger, so nothing is booked here.</p>
          {/if}

          {#if report.shares && cls.splits && cls.splits.length > 0}
            {@const shares = report.shares}
            {@const whole = unsignedAmount(shares.amount)}
            <h4 class="micro-label">Each ledger's share</h4>
            {#if shares.split_unfit}
              <Alert appearance="inline" variant="warn">
                The split's fixed amounts add up to more than {whole}, so an import would book this
                transaction nowhere until the split fits.
              </Alert>
            {:else}
              {#if shares.amount_assumed}
                <p class="caption share-note">
                  Worked out on {whole}, since the test has no amount.
                </p>
              {/if}
              <dl class="kv shares">
                {#each shares.ledgers as share (share.ledger)}
                  {@const part = unsignedAmount(share.amount)}
                  <dt>{share.ledger}</dt>
                  <dd class="share">
                    {#each share.postings as posting, i (i)}
                      <span class="share-line"
                        ><code class="code-chip">{posting.account}</code>
                        <span class="num">{unsignedAmount(posting.amount)}</span></span
                      >
                    {/each}
                    {#if part !== whole}
                      <span class="caption">{part} of {whole}</span>
                    {/if}
                    <span class="caption">
                      {#if share.contra}against <code class="code-chip">{share.contra}</code
                        >{:else}against the import's default account{/if}
                    </span>
                  </dd>
                {/each}
                {#each shares.archived as name (name)}
                  <dt>{name}</dt>
                  <dd class="muted">archived, so nothing is booked</dd>
                {/each}
                {#each shares.missing as name (name)}
                  <dt>{name}</dt>
                  <dd class="muted">no ledger file, so nothing is booked</dd>
                {/each}
                {#each untouched(shares) as name (name)}
                  <dt>{name}</dt>
                  <dd class="muted">no entry: no part goes there</dd>
                {/each}
              </dl>
            {/if}
          {/if}
        {/if}
        <p class="caption">{cls.considered} rules evaluated.</p>

        {#if report.dropped.length > 0}
          <Alert appearance="inline" variant="warn">
            Skipped as unreadable, so they did not run: rules {report.dropped.join(', ')}. A dropped
            skip rule imports a transaction that was meant to be excluded.
          </Alert>
        {/if}

        <h4 class="micro-label">Trace</h4>
        <ul class="divided-list">
          {#each report.trace as entry (entry.rule_id)}
            {@const outcome = outcomeOf(entry)}
            <li class="trace-row">
              <div class="trace-head">
                <span class="trace-rule num">rule {entry.rule_id}</span>
                <span class="trace-prio muted">p{entry.priority}</span>
                <Badge size="sm" variant={outcome.variant} uppercase={false}>{outcome.label}</Badge>
                {#if entry.hint}
                  <Badge size="sm" tone="subtle" uppercase={false}>suggestion</Badge>
                {/if}
                {#if outcomeDetail(entry)}
                  <span class="caption">{outcomeDetail(entry)}</span>
                {/if}
              </div>
              <RuleSentence description={describeRule(entry, categories, tags)} />
              {#each slotNotes(entry) as line (line)}
                <span class="caption">{line}</span>
              {/each}
            </li>
          {/each}
        </ul>
      </div>
    {/if}
  {/if}
</Card>

<style>
  .card-hint {
    margin: 0 0 var(--space-2);
  }

  .test-form {
    display: flex;
    flex-wrap: wrap;
    align-items: flex-end;
    gap: var(--space-2) var(--space-3);
    margin-bottom: var(--space-3);
  }

  .ctl-action {
    display: flex;
    align-items: center;
    gap: var(--space-1);
  }

  .result {
    border-top: 1px solid var(--border-subtle);
    padding-top: var(--space-3);
  }

  .result h4 {
    margin: var(--space-3) 0 var(--space-2);
  }

  .result h4:first-child {
    margin-top: 0;
  }

  /* One label width for both lists, so their values start in one column. */
  .result .kv {
    grid-template-columns: 9rem minmax(0, 1fr);
    font-size: var(--text-sm);
  }

  .tag-row {
    gap: var(--space-1);
  }

  .share-note {
    margin: 0 0 var(--space-2);
  }

  .share {
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
  }

  .share-line {
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: var(--space-2);
  }

  .missing {
    color: var(--status-danger-fg);
  }

  .skip-line {
    margin: 0 0 var(--space-2);
    font-size: var(--text-sm);
    color: var(--text-primary);
  }

  .trace-row {
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
    font-size: var(--text-xs);
  }

  .trace-head {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--space-1) var(--space-2);
  }

  .trace-rule {
    font-family: var(--font-mono);
    color: var(--text-primary);
  }
</style>
