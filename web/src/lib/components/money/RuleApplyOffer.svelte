<script lang="ts">
  import { onDestroy, untrack } from 'svelte';
  import { ConfirmDialog, SignedValue } from '@minot/ui';
  import { latest } from '@minot/ui/ui/latest';
  import { notifyError, notifySuccess, notifyWarning } from '@minot/ui/stores/notices';
  import { applyTransactionRule, type RuleApplyChange, type TransactionRule } from '$lib/money/api';

  /**
   * After a rule is saved, offer to apply it to the imported transactions it
   * would change. A dry run counts them first; when it finds none, nothing is
   * shown. Rows the user classified themselves are outside the rule's reach on
   * the server, so the offer never touches a decision the user made.
   *
   * The caller sets `rule` to the rule just saved and gets `onClose` once the
   * offer is over, applied or not.
   */
  interface Props {
    rule: TransactionRule | null;
    onClose: (applied: boolean) => void;
  }

  let { rule, onClose }: Props = $props();

  const NOTICE = { key: 'money:rule-apply' };
  const SHOWN = 5;

  let open = $state(false);
  let changed = $state(0);
  let changes: RuleApplyChange[] = $state([]);
  let applied = false;
  const runs = latest();
  onDestroy(() => runs.dispose());

  $effect(() => {
    const target = rule;
    untrack(() => {
      if (target) void dryRun(target.id);
      else {
        runs.invalidate();
        open = false;
      }
    });
  });

  async function dryRun(id: number) {
    const current = runs.next();
    applied = false;
    try {
      const resp = await applyTransactionRule(id, { dryRun: true });
      if (!current()) return;
      if (resp.changed === 0) {
        onClose(false);
        return;
      }
      changed = resp.changed;
      changes = resp.changes;
      open = true;
    } catch (e) {
      if (!current()) return;
      notifyError(
        e instanceof Error ? e.message : 'Could not check the imported transactions',
        NOTICE,
      );
      onClose(false);
    }
  }

  async function apply() {
    if (!rule) return;
    const resp = await applyTransactionRule(rule.id, { dryRun: false });
    applied = true;
    const n = resp.changed;
    notifySuccess(
      `Applied the rule to ${n} imported ${n === 1 ? 'transaction' : 'transactions'}`,
      NOTICE,
    );
    const failed = Object.keys(resp.booking?.failed ?? {});
    if (failed.length > 0) {
      notifyWarning(
        `${failed.join(', ')} refused the changes; the transactions stay as they were there.`,
        {
          key: 'money:rule-apply-failed',
        },
      );
    }
  }

  let wasOpen = false;
  $effect(() => {
    const now = open;
    untrack(() => {
      if (wasOpen && !now) onClose(applied);
      wasOpen = now;
    });
  });

  function side(s: RuleApplyChange['before']): string {
    const parts = [s.payee, s.category_label ?? 'No category', ...s.tags.map((t) => `#${t}`)];
    return parts.filter(Boolean).join(' · ');
  }
</script>

<ConfirmDialog
  bind:open
  title="Apply the rule to imported transactions"
  confirmLabel="Apply to {changed}"
  busyLabel="Applying…"
  cancelLabel="Not now"
  confirmVariant="primary"
  onConfirm={apply}
>
  {#snippet body()}
    <div class="vstack offer">
      <p>
        Apply to {changed} imported {changed === 1 ? 'transaction' : 'transactions'}? Their entries
        are rewritten in every ledger they book into. Transactions you classified yourself are left
        alone.
      </p>
      <ul class="list-reset vstack changes">
        {#each changes.slice(0, SHOWN) as change (change.id)}
          <li class="change">
            <span class="hstack change-head">
              <span class="truncate">{change.description}</span>
              <SignedValue value={Number(change.amount)} signed={false} />
            </span>
            <span class="caption">{side(change.before)} → {side(change.after)}</span>
          </li>
        {/each}
      </ul>
      {#if changed > SHOWN}
        <p class="caption">and {changed - SHOWN} more</p>
      {/if}
    </div>
  {/snippet}
</ConfirmDialog>

<style>
  .offer {
    --vstack-gap: var(--space-2);
  }

  .offer p {
    margin: 0;
  }

  .changes {
    --vstack-gap: var(--space-2);
  }

  .change {
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
    font-size: var(--text-sm);
  }

  .change-head {
    justify-content: space-between;
  }
</style>
