<script lang="ts">
  import { Disclosure } from '@minot/ui';
  import type { MailProvider, MailProviderStep } from '$lib/api';
  import { capabilityRows, splitSteps } from '$lib/mail/mailProviders';

  interface Props {
    provider: MailProvider;
    botName: string;
    /** Bindable: opened when somebody picks a provider. */
    open?: boolean;
  }

  let { provider, botName, open = $bindable(false) }: Props = $props();

  const steps = $derived(splitSteps(provider));
  const other = $derived(provider.id === '');
</script>

{#snippet stepRow(step: MailProviderStep)}
  <li>
    {step.text}
    {#if step.link}
      <a href={step.link} target="_blank" rel="noopener noreferrer">Instructions</a>
    {/if}
  </li>
{/snippet}

<!--
  What a mail provider can do and what has to be done there first. Setup and the
  admin Configuration page both show it under their provider select.
-->
<div class="vstack" style:--vstack-gap="var(--space-2)">
  {#if provider.own_domain}
    <p class="muted">
      An account at a mail provider is not enough: it has to be set up for {botName}'s domain first.
    </p>
  {/if}
  {#each provider.caveats as caveat (caveat)}
    <p class="muted">{caveat}</p>
  {/each}
  <Disclosure
    summary={other ? 'What to set up at your provider' : `What to set up: ${provider.name}`}
    bind:open
  >
    <div class="vstack">
      <ol>
        {#each steps.always as step (step.id)}{@render stepRow(step)}{/each}
      </ol>
      {#if steps.catchall.length}
        <div class="vstack" style:--vstack-gap="var(--space-2)">
          <p class="micro-label">Only for catch-all mode</p>
          <p class="muted">
            Catch-all mode makes every address at the domain {botName}'s. It is off until you turn
            on
            <code>catchall_domain</code> in Admin, Configuration. Do that once
            <code>istota email probe</code> has seen a message arrive through the rule.
          </p>
          <ol start={steps.always.length + 1}>
            {#each steps.catchall as step (step.id)}{@render stepRow(step)}{/each}
          </ol>
        </div>
      {/if}
      <dl>
        {#each capabilityRows(provider) as row (row.label)}
          <div>
            <dt class="muted">{row.label}</dt>
            <dd>{row.value}</dd>
          </div>
        {/each}
      </dl>
      {#if provider.website}
        <p>
          <a href={provider.website} target="_blank" rel="noopener noreferrer"
            >{provider.id === 'self_hosted'
              ? 'Stalwart’s website'
              : provider.id === 'gmail'
                ? 'Google’s page on IMAP'
                : `${provider.name}: plans and prices`}</a
          >
        </p>
      {/if}
    </div>
  </Disclosure>
</div>

<style>
  p,
  dl,
  dd {
    margin: 0;
  }

  ol {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
    margin: 0;
    padding-left: var(--space-6);
  }

  dl {
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
  }

  dl > div {
    display: flex;
    flex-wrap: wrap;
    column-gap: var(--space-2);
  }
</style>
