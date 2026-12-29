<script lang="ts">
  import { Alert, Button } from '@minot/ui';
  import type { MailDomainStore } from '$lib/mail/mailDomain.svelte';
  import { domainNote, suggestionNote } from '$lib/mail/mailProviders';

  interface Props {
    domain: MailDomainStore;
    /** The address in the page's field, which may have changed since the answer. */
    address: string;
    botName: string;
    providerName: string;
    /** Puts the suggested address in the field; absent where it cannot be changed. */
    onUse?: (address: string) => void;
    onCheck: () => void;
  }

  let { domain, address, botName, providerName, onUse, onCheck }: Props = $props();

  const names = $derived({ bot: botName, provider: providerName });
  const suggestion = $derived(domain.answer?.suggestion ?? null);
  const typed = $derived(address.trim());
  /** The suggestion is the topic while the field is empty or holds it. */
  const suggesting = $derived(
    !!suggestion && suggestion.state !== 'none' && (!typed || typed === suggestion.address),
  );
  const offered = $derived(suggesting && suggestion ? suggestionNote(suggestion, names) : null);
  const check = $derived(
    domain.answer && typed && domain.address === typed ? domain.answer.domain : null,
  );
  // The suggestion's own line already says there is no MX yet.
  const checked = $derived(
    check && !(suggesting && !['elsewhere', 'cname'].includes(check.state))
      ? domainNote(check, names)
      : null,
  );
  const usable = $derived(suggesting && !typed ? (suggestion?.address ?? '') : '');
  const note = $derived(
    domain.failed
      ? { variant: 'warn' as const, retry: true, text: 'Could not check the mail domain.' }
      : null,
  );
</script>

<!-- What DNS says about the bot's mail domain, beside the field with its address. -->
{#if domain.checking}
  <p class="caption" role="status">Checking the domain's MX record…</p>
{:else}
  {#each [note, offered, checked] as line, i (i)}
    {#if line}
      {@const offer = line === offered && onUse ? usable : ''}
      {#snippet buttons()}
        {#if offer}
          <Button variant="secondary" size="sm" onclick={() => onUse?.(offer)}
            >Use this address</Button
          >
        {/if}
        {#if line.retry}
          <Button variant="secondary" size="sm" onclick={onCheck}>Check again</Button>
        {/if}
      {/snippet}
      <Alert
        appearance="inline"
        variant={line.variant}
        role="status"
        actions={offer || line.retry ? buttons : undefined}>{line.text}</Alert
      >
    {/if}
  {/each}
{/if}

<style>
  p {
    margin: 0;
  }
</style>
