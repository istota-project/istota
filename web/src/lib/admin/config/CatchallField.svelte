<script lang="ts">
  import { onDestroy } from 'svelte';
  import { type AdminConfigField, type ConfigOp, type MailProbeResult } from '$lib/api';
  import { Alert, Badge, Button, Spinner } from '@minot/ui';
  import { notifyError } from '@minot/ui/stores/notices';
  import { probeRows, STAGE_TEXT, waitForMailProbe } from '$lib/mail/mailProbe';
  import FieldControl from './FieldControl.svelte';

  interface Props {
    field: AdminConfigField;
    op: ConfigOp | undefined;
    editable: boolean;
    problem?: string;
    onOp: (op: ConfigOp | null, path: string[]) => void;
  }

  let { field, op, editable, problem, onOp }: Props = $props();

  let running = $state('');
  let unanswered = $state(false);
  let result = $state<MailProbeResult | null>(null);
  const rows = $derived(result ? probeRows(result) : []);

  // Leaving ends the wait; the daemon still finishes the test and clears up.
  const unmounted = new AbortController();
  onDestroy(() => unmounted.abort());

  async function test() {
    if (running) return;
    running = STAGE_TEXT.queued;
    unanswered = false;
    result = null;
    try {
      const found = await waitForMailProbe((stage) => {
        running = STAGE_TEXT[stage] ?? running;
      }, unmounted.signal);
      if (unmounted.signal.aborted) return;
      result = found;
      unanswered = found === null;
    } catch (e) {
      if (unmounted.signal.aborted) return;
      notifyError((e as Error).message || 'The test could not be started.');
    } finally {
      running = '';
    }
  }
</script>

<!--
  `[email] catchall_domain` with the test of the bot's mail server under it. The
  test looks at the mailbox the server uses now, so a change not applied yet is
  not in it.
-->
<FieldControl {field} {op} {editable} {problem} {onOp} onSecret={() => {}}>
  <div class="vstack" style:--vstack-gap="var(--space-2)">
    <p class="caption">
      The test sends up to four messages from the bot's mailbox to its own domain and deletes them.
      It changes no setting, and it uses the settings that are applied now.
    </p>
    <div>
      <Button
        variant="secondary"
        size="sm"
        loading={!!running}
        loadingLabel="Testing…"
        onclick={() => void test()}>Test the mail server</Button
      >
    </div>
    {#if running}
      <p class="caption hstack" role="status"><Spinner size="sm" /> {running}</p>
    {:else if unanswered}
      <Alert appearance="inline" variant="warn" role="status"
        >The test has not been answered after six minutes. The scheduler may not be running.</Alert
      >
    {:else if result}
      <div class="vstack" style:--vstack-gap="var(--space-2)" role="status">
        {#if !result.ok}
          <Alert appearance="inline" variant="danger">{result.message}</Alert>
        {/if}
        {#if rows.length}
          <ul class="list-reset vstack" style:--vstack-gap="var(--space-2)">
            {#each rows as row (row.label)}
              <li>
                <span class="hstack wrap">
                  <span class="name">{row.label}</span>
                  <Badge size="sm" variant={row.variant} uppercase={false}>{row.badge}</Badge>
                </span>
                <p class="caption">{row.message}</p>
              </li>
            {/each}
          </ul>
        {/if}
        {#each result.notes as note, i (i)}
          <p class="caption">{note}</p>
        {/each}
      </div>
    {/if}
  </div>
</FieldControl>

<style>
  p {
    margin: 0;
  }

  .name {
    font-size: var(--text-sm);
  }
</style>
