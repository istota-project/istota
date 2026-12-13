<script lang="ts">
  import { onMount, untrack } from 'svelte';
  import { notifySuccess, notifyWarning } from '@minot/ui/stores/notices';
  import {
    getTransactionRules,
    type Category,
    type ImportedTransaction,
    type Tag,
    type TransactionRule,
  } from '$lib/money/api';
  import { ruleProposal, type RuleProposal } from '$lib/money/review';
  import RuleApplyOffer from './RuleApplyOffer.svelte';
  import TransactionRuleEditor from './TransactionRuleEditor.svelte';

  /**
   * "Always do this" for one imported transaction: the rule editor opened on
   * `ruleProposal`'s draft (a new rule, or the rule that set the category when
   * that is the one to change), then the offer to apply the saved rule to the
   * transactions it would change. Shared by Review and the transactions list,
   * so both open the same draft. `onDone` says whether anything was applied.
   */
  interface Props {
    transaction: ImportedTransaction;
    categories: Category[];
    tags: Tag[];
    ledgers: string[];
    onDone: (applied: boolean) => void;
    onCategoryCreated?: (category: Category) => void;
  }

  let { transaction, categories, tags, ledgers, onDone, onCategoryCreated }: Props = $props();

  const NOTICE = { key: 'money:rule-from-row' };

  let rules: TransactionRule[] = $state([]);
  let proposal: RuleProposal | null = $state(null);
  let offering: TransactionRule | null = $state(null);

  onMount(async () => {
    const row = untrack(() => transaction);
    try {
      rules = (await getTransactionRules()).rules;
    } catch {
      // Without them the draft cannot be checked against the rule that set the
      // category; the editor's preview still shows what the new rule matches.
      notifyWarning(
        'Could not read the rules, so a rule that already sets this category was not checked.',
        NOTICE,
      );
      rules = [];
    }
    proposal = ruleProposal(row, rules);
    if (proposal.shadowed && proposal.decidedBy) {
      notifyWarning(
        `Rule ${proposal.decidedBy.id} set this category and runs first at priority 0, so this rule will not change the category until rule ${proposal.decidedBy.id} is given a higher number.`,
        { ...NOTICE, duration: 0 },
      );
    }
  });

  function saved(rule: TransactionRule) {
    proposal = null;
    notifySuccess(`Saved rule ${rule.id}`, NOTICE);
    offering = rule;
  }
</script>

{#if proposal}
  <TransactionRuleEditor
    rule={proposal.rule}
    mode={proposal.mode}
    {categories}
    {tags}
    {ledgers}
    {rules}
    onSaved={saved}
    onCancel={() => onDone(false)}
    {onCategoryCreated}
  />
{/if}

<RuleApplyOffer
  rule={offering}
  onClose={(applied) => {
    offering = null;
    onDone(applied);
  }}
/>
