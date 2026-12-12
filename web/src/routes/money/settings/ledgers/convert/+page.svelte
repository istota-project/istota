<script lang="ts">
  import { onMount } from 'svelte';
  import { base } from '$app/paths';
  import {
    Alert,
    Button,
    Card,
    ConfirmDialog,
    EmptyState,
    LoadState,
    PageHeader,
    SettingsLayout,
    Timestamp,
  } from '@minot/ui';
  import { notifySuccess } from '@minot/ui/stores/notices';
  import {
    ApiError,
    applyMonarchConversion,
    checkMonarchConversion,
    getMonarchConversion,
    type ConversionCase,
    type ConversionEntry,
    type ConversionProposal,
  } from '$lib/money/api';
  import { describeCase, skipReason } from '$lib/money/conversion';
  import CategoryConversionTable from '$lib/components/money/CategoryConversionTable.svelte';

  /**
   * The Monarch category conversion: the proposal, edited, checked and
   * applied. Check and Convert run the same server checks; Convert writes
   * only when they pass. Revert is the CLI's alone.
   */

  const NOTICE = { key: 'money:convert-monarch' };

  let proposal = $state<ConversionProposal | null>(null);
  let entries: ConversionEntry[] = $state([]);
  let loading = $state(true);
  let loadError = $state('');

  let busy = $state(false);
  let checked = $state<{ rules: number; rows_checked: number } | null>(null);
  let cases: ConversionCase[] = $state([]);
  let refusal = $state('');
  let conflict = $state('');
  let fieldErrors: Record<string, string> = $state({});
  let confirmOpen = $state(false);

  async function load() {
    loading = true;
    try {
      proposal = await getMonarchConversion();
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
    checked = null;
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
      refusal = 'The converted rules would book these differently, so nothing was written.';
      return;
    }
    if (e.status === 400 && typeof e.payload?.field === 'string') {
      fieldErrors = { [e.payload.field]: e.message };
      refusal = e.message;
      return;
    }
    throw e;
  }

  async function check() {
    clearOutcome();
    busy = true;
    try {
      const result = await checkMonarchConversion(entries);
      checked = { rules: result.rules, rows_checked: result.rows_checked };
    } catch (e) {
      try {
        refused(e);
      } catch (other) {
        refusal = other instanceof Error ? other.message : 'The check failed';
      }
    } finally {
      busy = false;
    }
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
  const ledgers = $derived(proposal?.ledgers ?? []);
</script>

<SettingsLayout>
  <PageHeader
    title="Convert Monarch categories"
    back={{ href: `${base}/money/settings/ledgers`, label: 'Ledgers' }}
    align="start"
    description="Each Monarch category your rules book into an account becomes a category with an account per ledger. Household books the category's default account; each other ledger keeps the account it booked before."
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
          title="Proposal"
          description="Rename or group a new category, change a default account, or merge two entries that book the same accounts. Check runs the server's checks without writing anything."
        >
          {#snippet actions()}
            <div class="hstack">
              <Button
                variant="secondary"
                size="sm"
                onclick={check}
                loading={busy}
                loadingLabel="Checking…">Check</Button
              >
              <Button
                variant="primary"
                size="sm"
                onclick={() => (confirmOpen = true)}
                disabled={busy}>Convert</Button
              >
            </div>
          {/snippet}
          {#if checked}
            <Alert appearance="inline" variant="success">
              Checked {checked.rules} rules over {checked.rows_checked} synced transactions: every case
              books as it does now.
            </Alert>
          {/if}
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
              {#if cases.length > 0}
                <ul class="list-reset">
                  {#each cases as c, i (i)}<li>{describeCase(c)}</li>{/each}
                </ul>
              {/if}
            </Alert>
          {/if}
          <CategoryConversionTable
            {entries}
            {ledgers}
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
  message="Are you sure you want to convert {entries.length} entries into categories? The checks run again first, and nothing is written if any case would book differently. Reverting is a command-line step."
  confirmLabel="Convert"
  onConfirm={convert}
/>

<style>
  .refusal-lead {
    margin: 0;
  }
</style>
