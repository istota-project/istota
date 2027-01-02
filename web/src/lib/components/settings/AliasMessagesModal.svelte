<script lang="ts">
  import { base } from '$app/paths';
  import { onDestroy, onMount } from 'svelte';
  import { AuthError, getAliasMessages, type AliasMessage, type MailAlias } from '$lib/api';
  import { aliasName, mailTextParts } from '$lib/mail/aliases';
  import { getCurrentUser } from '$lib/userContext';
  import {
    Button,
    CopyButton,
    Disclosure,
    EmptyState,
    LoadState,
    Modal,
    Timestamp,
  } from '@minot/ui';
  import { notifyError } from '@minot/ui/stores/notices';
  import { latest } from '@minot/ui/ui/latest';

  /** The mail filed under one alias. A stranger wrote it, so it is drawn as text alone. */
  let { alias, onClose }: { alias: MailAlias; onClose: () => void } = $props();

  const LOAD_FAILED = 'Could not load the messages.';

  const identity = getCurrentUser();
  let messages = $state<AliasMessage[] | null>(null);
  let withheld = $state(0);
  let before = $state<number | null>(null);
  let loading = $state(true);
  let loadingOlder = $state(false);
  let error = $state('');
  const loads = latest();
  onDestroy(loads.dispose);

  async function load() {
    const current = loads.next();
    loading = true;
    error = '';
    try {
      const page = await getAliasMessages(alias.id);
      if (!current()) return;
      messages = page.messages;
      withheld = page.sign_in_mail_withheld;
      before = page.before;
    } catch (e) {
      if (!current()) return;
      if (e instanceof AuthError) identity.expireSession();
      else error = LOAD_FAILED;
    } finally {
      if (current()) loading = false;
    }
  }

  async function loadOlder() {
    if (before === null || !messages) return;
    const current = loads.next();
    loadingOlder = true;
    try {
      const page = await getAliasMessages(alias.id, before);
      if (!current()) return;
      messages = [...messages, ...page.messages];
      withheld += page.sign_in_mail_withheld;
      before = page.before;
    } catch (e) {
      if (!current()) return;
      if (e instanceof AuthError) identity.expireSession();
      else notifyError(LOAD_FAILED);
    } finally {
      if (current()) loadingOlder = false;
    }
  }

  onMount(load);

  const domains = $derived.by(() => {
    const more = alias.sender_domain_count - alias.sender_domains.length;
    return alias.sender_domains.join(', ') + (more > 0 ? ` and ${more} more` : '');
  });
</script>

<Modal open title={aliasName(alias)} width="40rem" onOpenChange={(next) => !next && onClose()}>
  <div class="alias-mail">
    <div>
      <div class="address">
        <span class="mono break">{alias.alias}</span>
        <CopyButton text={alias.alias} label="Copy address" copiedLabel="Address copied" />
      </div>
      {#if domains}<p class="caption break">From {domains}</p>{/if}
      {#if alias.credential}
        <p class="caption break">
          Credential: <a href="{base}/settings/credentials">{alias.credential}</a>
        </p>
      {/if}
      {#if alias.purpose === 'feed'}
        <p class="caption">
          Its mail is read into your feeds. What is here was held instead.
          <a href="{base}/feeds/settings">Feeds settings</a>
        </p>
      {/if}
    </div>
    <LoadState scope="card" {loading} {error} hasData={messages !== null} onRetry={load}>
      {#if messages?.length}
        <ul class="divided-list">
          {#each messages as message, index (message.id)}
            <li class="message">
              <div>
                <h3 class="subject" dir="auto">{message.subject || 'No subject'}</h3>
                <p class="caption break">
                  <bdi>{message.sender || 'Unknown sender'}</bdi> ·
                  <Timestamp
                    value={message.received_at}
                    format="datetime"
                    options={{ dateStyle: 'medium', timeStyle: 'short' }}
                  />
                </p>
              </div>
              {#if message.body_expired}
                <p class="caption">The text of this message is no longer kept.</p>
              {:else if !message.body?.trim()}
                <p class="caption">This message has no text.</p>
              {:else}
                <Disclosure summary="Text" open={index === 0}>
                  <!-- prettier-ignore -->
                  <div class="body" dir="auto">{#each mailTextParts(message.body) as part, i (i)}{#if part.href}<a
                    href={part.href} title={part.href} target="_blank" rel="noopener noreferrer"><bdi>{part.text}</bdi></a
                  >{:else}{part.text}{/if}{/each}</div>
                </Disclosure>
              {/if}
            </li>
          {/each}
        </ul>
      {:else if messages && before === null}
        <EmptyState size="sm">
          {#if alias.purpose === 'discard'}Mail to this address is counted and not kept.
          {:else if alias.purpose === 'feed'}No held mail.
          {:else}No mail here yet.{/if}
        </EmptyState>
      {/if}
      {#if withheld}
        <p class="caption">
          {withheld === 1 ? '1 message is' : `${withheld} messages are`} not shown, because
          {withheld === 1 ? 'it has' : 'they have'} to do with signing in to Istota.
        </p>
      {/if}
      {#if before !== null}
        <Button
          variant="secondary"
          size="sm"
          loading={loadingOlder}
          loadingLabel="Loading…"
          onclick={loadOlder}>Show older</Button
        >
      {/if}
    </LoadState>
  </div>
  {#snippet footer()}
    <Button variant="secondary" size="sm" onclick={onClose}>Close</Button>
  {/snippet}
</Modal>

<style>
  .alias-mail {
    display: flex;
    flex-direction: column;
    align-items: stretch;
    gap: var(--space-3);
  }
  .alias-mail p {
    margin: 0;
  }
  .alias-mail > :global(.btn) {
    align-self: flex-start;
  }
  .address {
    display: flex;
    align-items: center;
    gap: var(--space-1);
    font-size: var(--text-sm);
    color: var(--text-secondary);
  }
  .break {
    overflow-wrap: anywhere;
  }
  .message {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
  }
  .subject {
    font-size: var(--text-sm);
    font-weight: var(--weight-semibold);
    overflow-wrap: anywhere;
  }
  .body {
    white-space: pre-wrap;
    overflow-wrap: anywhere;
    font-size: var(--text-sm);
    line-height: var(--leading-normal);
    color: var(--text-primary);
  }
</style>
