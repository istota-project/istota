<script lang="ts">
  /**
   * What a person decides when they share a relic: a look at it and at its
   * source, who can open it where the caller asks that, which version others
   * get, and for how long. The Relics view's Share dialog and the page behind a
   * link from chat (`public/RelicShare`) both draw it. Nothing is shared here;
   * the caller has the button.
   *
   * The English beside each id is the registry's (`page.relic_choices.`).
   */
  import type { Snippet } from 'svelte';
  import { Button, Field, OptionCards, ToggleGroup } from '@minot/ui';
  import { english, type T } from '$lib/i18n/strings';
  import type { ShareDays, ShareVersion } from '$lib/publicApi';

  interface Props {
    botName: string;
    /** Where the page to be shared opens. */
    preview: string;
    /** Where its HTML is, as text. */
    source: string;
    version: ShareVersion;
    /** What the choice of a version means for the one others have now. */
    versionNote?: string;
    days: ShareDays;
    /** The choice of who can open it, where the caller asks that. */
    audience?: Snippet;
    /** Without that choice, what sharing means. It is anyone with the link unless said otherwise. */
    meaning?: string;
    t?: T;
  }

  let {
    botName,
    preview,
    source,
    version = $bindable(),
    versionNote,
    days = $bindable(),
    audience,
    meaning,
    t = english,
  }: Props = $props();

  const versionLabel = $derived(t('page.relic_choices.version', 'What is shared'));
  const daysLabel = $derived(t('page.relic_choices.duration', 'For how long'));
</script>

<div class="share-choices">
  {#if !audience}
    <p>
      {meaning ??
        t(
          'page.relic_choices.anyone',
          'Anyone with the link can open it. What you saved in the page is not shared.',
        )}
    </p>
  {/if}
  <div class="look">
    <Button variant="secondary" href={preview} target="_blank" rel="noopener noreferrer"
      >{t('page.relic_choices.preview', 'Open the page')}</Button
    >
    <Button variant="secondary" href={source} target="_blank" rel="noopener noreferrer"
      >{t('page.relic_choices.source', 'View source')}</Button
    >
  </div>
  {@render audience?.()}
  <Field label={versionLabel} description={versionNote}>
    <OptionCards
      label={versionLabel}
      bind:value={() => version, (next) => (version = next as ShareVersion)}
      options={[
        {
          value: 'this',
          title: t('page.relic_choices.version_this', 'This version'),
          description: t(
            'page.relic_choices.this_help',
            'Later versions stay private until you share the page again.',
          ),
        },
        {
          value: 'later',
          title: t('page.relic_choices.version_later', 'This and later versions'),
          description: t(
            'page.relic_choices.later_help',
            'Whatever {bot_name} saves here later is visible to everyone who can open it.',
            { bot_name: botName },
          ),
        },
      ]}
    />
  </Field>
  <Field label={daysLabel}>
    <ToggleGroup
      label={daysLabel}
      bind:value={() => days, (next) => (days = next as ShareDays)}
      options={[
        { value: '7', label: t('page.relic_choices.days_7', '7 days') },
        { value: '30', label: t('page.relic_choices.days_30', '30 days') },
        { value: 'none', label: t('page.relic_choices.days_none', 'Until I stop it') },
      ]}
    />
  </Field>
</div>

<style>
  .share-choices {
    display: flex;
    flex-direction: column;
    gap: var(--space-3);
  }

  .share-choices p {
    margin: 0;
  }

  .look {
    display: flex;
    flex-wrap: wrap;
    gap: var(--space-2);
  }

  .look > :global(*) {
    flex: 1 1 8rem;
  }
</style>
