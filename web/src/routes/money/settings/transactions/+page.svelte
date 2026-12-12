<script lang="ts">
  import { tick } from 'svelte';
  import { SettingsLayout } from '@minot/ui';
  import TransactionRulesCard from '$lib/components/money/TransactionRulesCard.svelte';
  import TransactionRuleTestCard from '$lib/components/money/TransactionRuleTestCard.svelte';
  import TransactionRuleCoverageCard from '$lib/components/money/TransactionRuleCoverageCard.svelte';
  import MonarchProfilesCard from '$lib/components/money/MonarchProfilesCard.svelte';

  // Each card loads its own data and owns its own writes, so this page is the
  // frame and nothing else. The order is the working order: the rules, a way
  // to try them, what the imports actually carried, then the Monarch
  // profiles. The one thing the page carries between cards is the rule
  // list's tag-skip filter, which the profiles card asks for.

  let ruleShape: '' | 'tag-skip' = $state('');

  async function showTagSkips() {
    ruleShape = 'tag-skip';
    await tick();
    document.getElementById('transaction-rules')?.scrollIntoView({ block: 'start' });
  }
</script>

<SettingsLayout
  title="Transactions"
  description="How an imported transaction is classified and where it books. One ordered pass of rules per transaction, shared by the API sync and a CSV import."
>
  <TransactionRulesCard bind:shape={ruleShape} />
  <TransactionRuleTestCard />
  <TransactionRuleCoverageCard />
  <MonarchProfilesCard onShowTagSkips={showTagSkips} />
</SettingsLayout>
