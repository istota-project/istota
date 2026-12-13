<script lang="ts">
  import { SettingsLayout } from '@minot/ui';
  import { page } from '$app/state';
  import TransactionRulesCard from '$lib/components/money/TransactionRulesCard.svelte';
  import TransactionRuleTestCard from '$lib/components/money/TransactionRuleTestCard.svelte';
  import TransactionRuleCoverageCard from '$lib/components/money/TransactionRuleCoverageCard.svelte';
  import ImportLayoutsCard from '$lib/components/money/ImportLayoutsCard.svelte';

  // Each card loads its own data and owns its own writes, so this page is the
  // frame and nothing else. The order is the working order: the rules, a way
  // to try them, then what the imports actually carried, then how a bank's
  // CSV is read (the layouts statement conversion saved). `?rules=tag-skip` is
  // the Ledgers section's Monarch profiles card linking to the skip rules a
  // profile's exclude tags became; it sets the list's filter once, on arrival.
  // `?rule=<id>` opens one rule's editor, for the Monarch switch's problems.

  let ruleShape: '' | 'tag-skip' = $state(
    page.url.searchParams.get('rules') === 'tag-skip' ? 'tag-skip' : '',
  );
  const ruleParam = Number(page.url.searchParams.get('rule'));
  const openRule = Number.isInteger(ruleParam) && ruleParam > 0 ? ruleParam : null;
</script>

<SettingsLayout
  title="Transactions"
  description="How an imported transaction is classified and where it books. One ordered pass of rules per transaction, shared by the API sync and a CSV import."
>
  <TransactionRulesCard bind:shape={ruleShape} {openRule} />
  <TransactionRuleTestCard />
  <TransactionRuleCoverageCard />
  <ImportLayoutsCard />
</SettingsLayout>
