<script lang="ts">
  import { onMount } from 'svelte';
  import { base } from '$app/paths';
  import {
    Alert,
    Button,
    Card,
    ConfirmDialog,
    EmptyState,
    Icon,
    Input,
    LoadState,
    PageHeader,
    SettingsLayout,
    Timestamp,
  } from '@minot/ui';
  import { Search } from '@lucide/svelte';
  import { notifySuccess } from '@minot/ui/stores/notices';
  import {
    ApiError,
    applyMonarchConversion,
    getLedgerSettings,
    getMonarchConversion,
    type ConversionCase,
    type ConversionEntry,
    type ConversionProposal,
  } from '$lib/money/api';
  import { describeCase, skipReason } from '$lib/money/conversion';
  import CategoryConversionTable from '$lib/components/money/CategoryConversionTable.svelte';

  /**
   * The Monarch category conversion: the proposal, edited and applied.
   * Convert runs the server's checks first and writes only when they pass,
   * so there is no separate check step. Revert is the CLI's alone.
   */

  const NOTICE = { key: 'money:convert-monarch' };

  let proposal = $state<ConversionProposal | null>(null);
  let entries: ConversionEntry[] = $state([]);
  let loading = $state(true);
  let loadError = $state('');

  let busy = $state(false);
  let query = $state('');
  let cases: ConversionCase[] = $state([]);
  let refusal = $state('');
  let conflict = $state('');
  let fieldErrors: Record<string, string> = $state({});
  let confirmOpen = $state(false);

  /** The ledger that takes everything, or would: named in the text, never assumed. */
  let allName = $state('');

  async function load() {
    loading = true;
    try {
      const [next, settings] = await Promise.all([getMonarchConversion(), getLedgerSettings()]);
      proposal = next;
      const active = settings.ledgers.filter((l) => l.archived_at === null);
      const booked = new Set(
        next.entries.flatMap((e) => Object.keys(e.ledger_accounts).map((l) => l.toLowerCase())),
      );
      const takesAll = active.find((l) => l.takes === 'all');
      const other = active.find((l) => !booked.has(l.name.toLowerCase()));
      allName = (takesAll ?? other)?.name ?? '';
      entries = proposal.entries;
      loadError = '';
    } catch (e) {
      loadError = e instanceof Error ? e.message : 'Failed to load the conversion';
    } finally {
      loading = false;
    }
    clearOutcome();
  }

  onMount(load);

  function clearOutcome() {
    cases = [];
    refusal = '';
    conflict = '';
    fieldErrors = {};
  }

  function edited(next: ConversionEntry[]) {
    entries = next;
    // A check said something about the plan as it was; it no longer holds.
    clearOutcome();
  }

  /** Puts a refusal where it belongs; rethrows what is not a refusal. */
  function refused(e: unknown) {
    if (!(e instanceof ApiError)) throw e;
    if (e.status === 409) {
      conflict = e.message;
      return;
    }
    if (e.status === 400 && Array.isArray(e.payload?.cases)) {
      cases = e.payload.cases;
      refusal =
        'Nothing was converted: these would book differently in a ledger your rules already book into.';
      return;
    }
    if (e.status === 400 && typeof e.payload?.field === 'string') {
      fieldErrors = { [e.payload.field]: e.message };
      refusal = e.message;
      return;
    }
    throw e;
  }

  async function convert() {
    clearOutcome();
    busy = true;
    try {
      const result = await applyMonarchConversion(entries);
      notifySuccess(
        `Converted ${result.converted} rule${result.converted === 1 ? '' : 's'} into categories`,
        NOTICE,
      );
    } catch (e) {
      busy = false;
      refused(e);
      return;
    }
    busy = false;
    await load();
  }

  const done = $derived(!!proposal?.converted_at);
  const caseRows = $derived(cases.filter((c) => c.was !== undefined && c.monarch_category));
  const caseOthers = $derived(cases.filter((c) => !(c.was !== undefined && c.monarch_category)));
  const ledgers = $derived(proposal?.ledgers ?? []);
  /** The ledgers the old rules book into, which must book exactly as before. */
  const taggedName = $derived(
    ledgers.filter((l) => entries.some((e) => !!e.ledger_accounts[l])).join(' and ') ||
      'the ledgers your rules book',
  );
  const allText = $derived(allName ? `the ${allName} ledger` : 'every other ledger');
  const taggedPhrase = $derived.by(() => {
    const booked = ledgers.filter((l) => entries.some((e) => !!e.ledger_accounts[l]));
    if (booked.length === 0) return 'Each ledger your rules book keeps';
    return booked.length === 1
      ? `The ${booked[0]} ledger keeps`
      : `The ${booked.join(' and ')} ledgers keep`;
  });
</script>

<SettingsLayout>
  <PageHeader
    title="Convert Monarch categories"
    back={{ href: `${base}/money/settings/ledgers`, label: 'Ledgers' }}
    align="start"
    description="Each Monarch category your rules map to an account becomes a category. {taggedPhrase} booking exactly the account it books today. The default account is what {allText} books for it."
  />

  <LoadState {loading} error={loadError} onRetry={load}>
    {#if proposal}
      {#if done}
        <Alert variant="success" title="The conversion is done">
          Converted <Timestamp value={proposal.converted_at ?? ''} format="datetime" />. The
          categories it made are under Categories. To put the rules back, run
          <code>istota money categories convert-monarch --revert</code>.
        </Alert>
      {/if}

      {#if entries.length === 0}
        {#if !done}
          <EmptyState
            >No Monarch category rules book an account, so there is nothing to convert.</EmptyState
          >
        {/if}
      {:else}
        <Card
          title="{entries.length} categories to convert"
          description="Check the default accounts, rename or group a new category from its menu, or merge two that book the same accounts."
        >
          {#snippet actions()}
            <Button
              variant="primary"
              size="sm"
              onclick={() => (confirmOpen = true)}
              loading={busy}
              loadingLabel="Converting…">Convert</Button
            >
          {/snippet}
          {#if conflict}
            <Alert appearance="inline" variant="warn" title="The rules changed">
              {conflict}
              {#snippet actions()}
                <Button variant="secondary" size="sm" onclick={load}>Load a new proposal</Button>
              {/snippet}
            </Alert>
          {/if}
          {#if refusal}
            <Alert appearance="inline" variant="danger">
              <p class="refusal-lead">{refusal}</p>
              {#if caseRows.length > 0}
                <div class="table-scroll">
                  <table class="table table--dense">
                    <thead>
                      <tr
                        ><th>Monarch category</th><th>Ledger</th><th>Books now</th><th
                          >Would book</th
                        ></tr
                      >
                    </thead>
                    <tbody>
                      {#each caseRows as c, i (i)}
                        <tr>
                          <td>{c.monarch_category}</td>
                          <td>{c.ledger}</td>
                          <td><code>{c.was}</code></td>
                          <td><code>{c.would_be}</code></td>
                        </tr>
                      {/each}
                    </tbody>
                  </table>
                </div>
              {/if}
              {#if caseOthers.length > 0}
                <ul class="list-reset">
                  {#each caseOthers as c, i (i)}<li>{describeCase(c)}</li>{/each}
                </ul>
              {/if}
            </Alert>
          {/if}
          <div class="toolbar control-row">
            <Input
              type="search"
              size="toolbar"
              clearable
              bind:value={query}
              placeholder="Search categories and accounts"
              aria-label="Search categories and accounts"
            >
              {#snippet prefix()}<Icon icon={Search} size="xs" />{/snippet}
            </Input>
          </div>
          <CategoryConversionTable
            {entries}
            {ledgers}
            {query}
            defaultLabel={allName ? `In ${allName}` : 'Default account'}
            onchange={edited}
            errors={fieldErrors}
            disabled={busy}
          />
        </Card>
      {/if}

      {#if proposal.not_converted.length > 0}
        <Card
          title="Rules left as they are"
          description="These Monarch rules book an account but do not fit a category, so the conversion leaves them unchanged. They keep working."
        >
          <ul class="divided-list">
            {#each proposal.not_converted as rule (rule.id)}
              <li>Rule {rule.id}: {skipReason(rule.reason)}.</li>
            {/each}
          </ul>
        </Card>
      {/if}
    {/if}
  </LoadState>
</SettingsLayout>

<ConfirmDialog
  bind:open={confirmOpen}
  title="Convert the Monarch categories"
  message="Are you sure you want to convert {entries.length} Monarch categories? The checks run first, and nothing is written if {taggedName} would book anything differently. Reverting is a command-line step."
  confirmLabel="Convert"
  onConfirm={convert}
/>

<style>
  .refusal-lead {
    margin: 0;
  }
</style>
