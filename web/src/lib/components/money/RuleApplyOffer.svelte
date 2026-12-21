<script lang="ts">
  import { onDestroy, untrack } from 'svelte';
  import { Badge, Button, Checkbox, ConfirmDialog, SignedValue } from '@minot/ui';
  import { latest } from '@minot/ui/ui/latest';
  import { notifyError, notifySuccess, notifyWarning } from '@minot/ui/stores/notices';
  import { unsignedAmount } from '$lib/money/splits';
  import {
    ApiError,
    applyTransactionRule,
    type RuleApplyBooking,
    type RuleApplyChange,
    type RuleApplyResult,
    type TransactionRule,
  } from '$lib/money/api';

  /**
   * After a rule is saved, offer to apply it to the imported transactions it
   * matches. Applying runs that rule's own actions and nothing else, so a
   * tag rule changes tags and leaves every other field as it was. A dry run
   * lists every change first, a page at a time, with each ledger whose entry
   * would move (a split's postings and amounts included); when it finds
   * nothing to change, nothing is shown. Applying
   * sends back the dry run's token, and when the rows changed in between the
   * server refuses and the list is read again.
   *
   * Transactions the user classified are left alone unless the box is ticked,
   * and even then they only get the rule's tags.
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
  const PAGE = 50;

  let open = $state(false);
  let result = $state<RuleApplyResult | null>(null);
  let changes: RuleApplyChange[] = $state([]);
  let includeUser = $state(false);
  let loadingMore = $state(false);
  /** A dry run is on its way; applying waits for it, since its token is the one to send. */
  let checking = $state(false);
  let staleNote = $state('');
  let applied = false;
  const runs = latest();
  onDestroy(() => runs.dispose());

  $effect(() => {
    const target = rule;
    untrack(() => {
      if (target) {
        includeUser = false;
        void dryRun(target.id, { first: true });
      } else {
        runs.invalidate();
        open = false;
      }
    });
  });

  /** Only a rule that adds tags can do anything to a row the user classified. */
  const addsTags = $derived(rule?.actions?.some((a) => a.type === 'tags') ?? false);

  async function dryRun(id: number, { first = false } = {}) {
    const current = runs.next();
    if (first) applied = false;
    checking = true;
    try {
      const resp = await applyTransactionRule(id, { dryRun: true, includeUser, limit: PAGE });
      if (!current()) return;
      if (first && resp.changed === 0 && (resp.summary.user_rows_left === 0 || !addsTags)) {
        onClose(false);
        return;
      }
      result = resp;
      changes = resp.changes;
      open = true;
    } catch (e) {
      if (!current()) return;
      notifyError(
        e instanceof Error ? e.message : 'Could not check the imported transactions',
        NOTICE,
      );
      if (first) onClose(false);
    } finally {
      if (current()) checking = false;
    }
  }

  async function loadMore() {
    if (!rule || !result) return;
    const current = runs.next();
    loadingMore = true;
    try {
      const resp = await applyTransactionRule(rule.id, {
        dryRun: true,
        includeUser,
        limit: PAGE,
        offset: changes.length,
      });
      if (!current()) return;
      if (resp.token !== result.token) {
        // The rows moved under the list: read it again rather than splice two readings.
        loadingMore = false;
        await dryRun(rule.id);
        return;
      }
      changes = [...changes, ...resp.changes];
    } catch (e) {
      if (!current()) return;
      notifyError(e instanceof Error ? e.message : 'Could not load more changes', NOTICE);
    } finally {
      // Unconditional: a dry run that superseded this page still leaves the button.
      loadingMore = false;
    }
  }

  function setIncludeUser(value: boolean) {
    includeUser = value;
    staleNote = '';
    if (rule) void dryRun(rule.id);
  }

  async function apply() {
    if (!rule || !result) return;
    staleNote = '';
    let resp: RuleApplyResult;
    try {
      resp = await applyTransactionRule(rule.id, {
        dryRun: false,
        includeUser,
        token: result.token,
      });
    } catch (e) {
      if (e instanceof ApiError && e.status === 409 && e.payload?.stale) {
        staleNote =
          'The transactions changed since this list was made. It shows them as they are now.';
        await dryRun(rule.id);
        return false;
      }
      throw e;
    }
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

  /** A booking as its posting accounts, with each amount where the row is split. */
  function booked(b: RuleApplyBooking | null): string {
    if (!b) return 'not booked';
    if (!b.postings || b.postings.length === 0) return b.posting;
    return b.postings.map((p) => `${p.account} ${unsignedAmount(p.amount)}`).join(', ');
  }

  /** The contra, named only where it is what moves. */
  function contraMove(b: RuleApplyChange['bookings'][number]): string {
    const before = b.before?.contra ?? null;
    const after = b.after?.contra ?? null;
    if (!b.before || !b.after || before === after) return '';
    return `against ${before ?? 'the import account'} → ${after ?? 'the import account'}`;
  }

  function plural(n: number, one: string, many: string): string {
    return `${n} ${n === 1 ? one : many}`;
  }

  const summaryLines = $derived.by(() => {
    if (!result) return [];
    const s = result.summary;
    const lines: string[] = [];
    if (s.tag_added)
      lines.push(`${plural(s.tag_added, 'transaction gets', 'transactions get')} a tag`);
    if (s.category_changed)
      lines.push(`${plural(s.category_changed, 'category changes', 'categories change')}`);
    if (s.payee_changed) lines.push(`${plural(s.payee_changed, 'payee changes', 'payees change')}`);
    if (s.notes_changed) lines.push(`${plural(s.notes_changed, 'note changes', 'notes change')}`);
    if (s.skipped) lines.push(`${plural(s.skipped, 'transaction is', 'transactions are')} skipped`);
    if (s.split_changed) lines.push(`${plural(s.split_changed, 'split changes', 'splits change')}`);
    if (s.split_unfit)
      lines.push(
        `${plural(s.split_unfit, 'split does', 'splits do')} not fit, so ${s.split_unfit === 1 ? 'its transaction waits' : 'their transactions wait'} in Review`,
      );
    for (const [ledger, n] of Object.entries(s.booking_moved)) {
      lines.push(`${plural(n, 'entry moves', 'entries move')} in ${ledger}`);
    }
    if (s.user_rows)
      lines.push(
        `${plural(s.user_rows, 'transaction', 'transactions')} you classified get its tags`,
      );
    return lines;
  });

  const confirmLabel = $derived(result ? `Apply to ${result.changed}` : 'Apply');
</script>

<ConfirmDialog
  bind:open
  title="Apply the rule to imported transactions"
  {confirmLabel}
  busyLabel="Applying…"
  cancelLabel="Not now"
  confirmVariant="primary"
  confirmDisabled={!result || result.changed === 0 || checking}
  error={staleNote}
  width="520px"
  onConfirm={apply}
>
  {#snippet body()}
    {#if result}
      <div class="vstack offer">
        <p>
          {#if result.changed === 0}
            Nothing to change.
          {:else}
            Apply to {plural(result.changed, 'imported transaction', 'imported transactions')}? Only
            this rule’s actions are applied; everything else stays as it is.
          {/if}
        </p>
        {#if summaryLines.length > 0}
          <ul class="summary caption">
            {#each summaryLines as line (line)}
              <li>{line}</li>
            {/each}
          </ul>
        {/if}
        {#if addsTags && (result.summary.user_rows_left > 0 || includeUser)}
          <Checkbox
            checked={includeUser}
            onchange={setIncludeUser}
            label={includeUser
              ? 'Also add its tags to transactions you classified'
              : `Also add its tags to ${plural(result.summary.user_rows_left, 'transaction', 'transactions')} you classified`}
          />
        {/if}
        <ul class="list-reset vstack changes">
          {#each changes as change (change.id)}
            <li class="change">
              <span class="hstack change-head">
                <span class="truncate">{change.description}</span>
                {#if change.user}<Badge size="sm" variant="info">yours</Badge>{/if}
                <SignedValue value={Number(change.amount)} signed={false} />
              </span>
              <span class="caption">{side(change.before)} → {side(change.after)}</span>
              {#each change.bookings as b (b.ledger)}
                {@const contra = contraMove(b)}
                <span class="caption booking">
                  {b.ledger}: <code>{booked(b.before)}</code> →
                  <code>{booked(b.after)}</code>{#if contra}, {contra}{/if}
                </span>
              {/each}
            </li>
          {/each}
        </ul>
        {#if changes.length < result.changed}
          <div>
            <Button variant="secondary" size="sm" loading={loadingMore} onclick={loadMore}>
              Show {Math.min(PAGE, result.changed - changes.length)} more of {result.changed -
                changes.length}
            </Button>
          </div>
        {/if}
      </div>
    {/if}
  {/snippet}
</ConfirmDialog>

<style>
  .offer {
    --vstack-gap: var(--space-2);
  }

  .offer p {
    margin: 0;
  }

  .summary {
    margin: 0;
    padding-inline-start: var(--space-4);
  }

  .changes {
    --vstack-gap: var(--space-2);
    max-height: 40vh;
    overflow-y: auto;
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

  .booking code {
    font-size: var(--text-xs);
  }
</style>
