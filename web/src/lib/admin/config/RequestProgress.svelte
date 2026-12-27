<script lang="ts">
  import { onMount } from 'svelte';
  import {
    cancelConfigRequest,
    getAdminConfig,
    getConfigRequest,
    type AdminConfigView,
    type ConfigRequest,
  } from '$lib/api';
  import { Alert, Button, Card, Spinner } from '@minot/ui';
  import { waitForAnswer } from '$lib/waitForAnswer';
  import {
    NOT_PICKED_UP_MS,
    POLL_MS,
    RESTART_DEADLINE_MS,
    restartPollTimeoutMs,
    restartedAfter,
  } from './progress';

  interface Props {
    requestId: number;
    /** The view from the restarted process, once it has come back. */
    onApplied: (view: AdminConfigView) => void;
    /** Close a finished request's report. */
    onDismiss: () => void;
  }

  let { requestId, onApplied, onDismiss }: Props = $props();

  let request = $state<ConfigRequest | null>(null);
  let phase = $state<'following' | 'restarting' | 'finished' | 'lost' | 'refused'>('following');
  let notPickedUp = $state(false);
  let unreachable = $state(false);
  let cancelling = $state(false);
  let cancelError = $state('');
  let refusal = $state('');
  const waiting = new AbortController();
  const { signal } = waiting;

  const TERMINAL = new Set(['applied', 'unchanged', 'refused', 'failed', 'cancelled']);

  /** Follow the request to its end, and an applied one to the restarted process. */
  async function follow() {
    try {
      const done = await waitForRequest();
      if (!done) return;
      if (done.status === 'applied') await waitForRestart(done.finished_at);
      else phase = 'finished';
    } catch (e) {
      if (signal.aborted) return;
      phase = 'refused';
      refusal = e instanceof Error ? e.message : '';
    }
  }

  /** Null only once the page has gone or the change was cancelled here. */
  function waitForRequest() {
    const since = Date.now();
    const checkPickedUp = () => {
      notPickedUp = request?.status === 'pending' && Date.now() - since >= NOT_PICKED_UP_MS;
    };
    return waitForAnswer(
      // No signal: a read left behind ends at its own limit.
      ({ timeoutMs }) => getConfigRequest(requestId, timeoutMs),
      (next) => {
        request = next;
        unreachable = false;
        checkPickedUp();
        return TERMINAL.has(next.status) ? next : undefined;
      },
      {
        pollMs: POLL_MS,
        readAtOnce: true,
        signal,
        onFailure: () => {
          unreachable = true;
          checkPickedUp();
        },
      },
    );
  }

  /** After `applied` the host restarts the stack; the result is only the new
   *  state once a process that started after the change answers. */
  async function waitForRestart(finishedAt: string | null) {
    phase = 'restarting';
    const view = await waitForAnswer(
      ({ timeoutMs }) => getAdminConfig(timeoutMs),
      (next) => (restartedAfter(next.started_at, finishedAt) ? next : undefined),
      {
        pollMs: POLL_MS,
        readAtOnce: true,
        deadlineMs: RESTART_DEADLINE_MS,
        readTimeoutMs: restartPollTimeoutMs,
        signal,
      },
    );
    if (signal.aborted) return;
    phase = view ? 'finished' : 'lost';
    if (view) onApplied(view);
  }

  async function cancel() {
    cancelling = true;
    cancelError = '';
    try {
      await cancelConfigRequest(requestId);
      request = request ? { ...request, status: 'cancelled' } : request;
      phase = 'finished';
      waiting.abort();
    } catch (e) {
      cancelError = e instanceof Error ? e.message : 'The request could not be cancelled.';
    } finally {
      cancelling = false;
    }
  }

  onMount(() => {
    void follow();
    return () => waiting.abort();
  });
</script>

<Card title="Change #{requestId}" class="request-progress" aria-live="polite">
  {#if phase === 'lost'}
    <Alert appearance="inline" variant="danger">
      Istota has not come back three minutes after applying the change. On the host, run
      <code>istota-stack apply</code> with an earlier plan, or copy
      <code>config/config.toml.bak.&lt;timestamp&gt;</code> back as uid 10001 and run
      <code>istota-stack down</code>, then <code>istota-stack up</code>. The change's history is
      kept for when the web returns.
    </Alert>
  {:else if phase === 'refused'}
    <Alert appearance="inline" variant="warn">
      This page can no longer follow this change. Reload it to see where the change stands.
    </Alert>
    {#if refusal}<p class="caption">{refusal}</p>{/if}
  {:else if phase === 'restarting'}
    <p><Spinner /> Applied. Waiting for Istota to restart…</p>
  {:else if !request || request.status === 'pending'}
    <p><Spinner /> Waiting for the host…</p>
    {#if notPickedUp}
      <Alert appearance="inline" variant="warn">
        The host has not picked this up after two minutes. The config applier may not be running on
        the host; you can cancel the change while it is waiting.
      </Alert>
    {/if}
    {#if request}
      <div class="form-actions">
        <Button variant="secondary" onclick={cancel} loading={cancelling} loadingLabel="Cancelling…"
          >Cancel change</Button
        >
      </div>
    {/if}
    {#if cancelError}<p class="form-error">{cancelError}</p>{/if}
  {:else if request.status === 'taken'}
    <p><Spinner /> Applying…</p>
  {:else if request.status === 'building'}
    <p><Spinner /> Building the image this change needs…</p>
  {:else if request.status === 'applied'}
    <Alert appearance="inline" variant="success"
      >Applied. Istota restarted with the new configuration.</Alert
    >
  {:else if request.status === 'unchanged'}
    <Alert appearance="inline" variant="info"
      >The host found nothing to change; nothing was restarted.</Alert
    >
  {:else if request.status === 'cancelled'}
    <Alert appearance="inline" variant="info">Cancelled. Nothing was changed.</Alert>
  {:else if request.status === 'refused'}
    <Alert appearance="inline" variant="danger"
      >The host refused the change. Nothing was written.</Alert
    >
  {:else if request.status === 'failed'}
    <Alert appearance="inline" variant="danger">
      The change failed part way. Istota was restarted so that what runs matches what was written.
    </Alert>
  {/if}

  {#if unreachable && phase === 'following'}
    <p class="caption">Istota is not answering; still trying.</p>
  {/if}

  {#if request?.output_text && (request.status === 'refused' || request.status === 'failed')}
    <pre class="output">{request.output_text}</pre>
  {/if}

  {#if phase === 'finished' || phase === 'lost' || phase === 'refused'}
    <div class="form-actions">
      <Button variant="secondary" onclick={onDismiss}>Dismiss</Button>
    </div>
  {/if}
</Card>

<style>
  :global(.request-progress) p {
    margin: 0 0 var(--space-2);
  }

  .output {
    margin: 0 0 var(--space-2);
    padding: var(--space-2);
    max-height: 16rem;
    overflow: auto;
    font-family: var(--font-mono);
    font-size: var(--text-xs);
    background: var(--surface-base);
    border-radius: var(--radius-sm);
    white-space: pre-wrap;
  }
</style>
