<script lang="ts">
  import { notifyError } from '@minot/ui/stores/notices';
  import { EmptyState, Field, Timestamp } from '@minot/ui';
  import { getEmailThreadGrants, revokeEmailThreadGrant, type EmailThreadGrants } from '$lib/api';

  interface Props {
    roomId: number;
  }

  let { roomId }: Props = $props();

  let data = $state<EmailThreadGrants | null>(null);
  // Only the thread's host is answered. Anyone else gets a 404, and the
  // section is left out rather than reported as a failure.
  let hidden = $state(false);
  let error = $state('');
  let revoking = $state<string | null>(null);

  async function load() {
    const forRoom = roomId;
    error = '';
    try {
      const grants = await getEmailThreadGrants(forRoom);
      if (forRoom === roomId) data = grants;
    } catch (e) {
      if (forRoom !== roomId) return;
      if ((e as { status?: number }).status === 404) hidden = true;
      else error = 'Couldn’t load who Istota may mail on this thread.';
    }
  }

  $effect(() => {
    void roomId;
    data = null;
    hidden = false;
    load();
  });

  // No confirmation: the next approval on the thread grants them again.
  async function revoke(address: string) {
    const forRoom = roomId;
    revoking = address;
    try {
      await revokeEmailThreadGrant(forRoom, address);
    } catch (e) {
      notifyError(e instanceof Error && e.message ? e.message : `Couldn’t revoke ${address}.`);
    } finally {
      revoking = null;
    }
    if (forRoom === roomId) await load();
  }
</script>

{#if !hidden}
  <Field label="Mail without approval">
    <div class="grants">
      <p class="caption">
        People on this thread Istota can reply to without asking you, under your current sending
        setting.
      </p>
      {#if data && data.policy !== 'outside_threads'}
        <p class="caption">
          These only apply when Sending mail is set to approve mail except on threads you’re part
          of.
        </p>
      {/if}
      {#if data}
        {#if data.grants.length}
          <ul class="list-reset">
            {#each data.grants as g (g.address)}
              <li>
                <span class="address">{g.address}</span>
                {#if g.live}
                  <span class="caption">since <Timestamp value={g.granted_at} /></span>
                {:else}
                  <span class="caption">lapsed</span>
                {/if}
                <!-- A lapsed grant comes back if the idle days are raised, so it is revocable too. -->
                <button
                  class="revoke button-reset caption"
                  type="button"
                  disabled={revoking !== null}
                  aria-label={`Revoke ${g.address}`}
                  onclick={() => revoke(g.address)}
                >
                  Revoke
                </button>
              </li>
            {/each}
          </ul>
        {:else}
          <EmptyState size="sm">No one on this thread yet.</EmptyState>
        {/if}
      {:else if error}
        <p class="form-error">{error}</p>
      {:else}
        <p class="caption">Loading…</p>
      {/if}
    </div>
  </Field>
{/if}

<style>
  li {
    display: flex;
    align-items: center;
    gap: var(--space-2);
    padding: var(--space-1) 0;
    font-size: var(--text-sm);
  }
  .address {
    color: var(--text-primary);
    overflow-wrap: anywhere;
  }
  .revoke {
    margin-left: auto;
  }
  .revoke:hover:not(:disabled) {
    color: var(--status-danger-fg);
  }
  p {
    margin: var(--space-1) 0 0;
  }
  .grants > p:first-child {
    margin-top: 0;
  }
</style>
