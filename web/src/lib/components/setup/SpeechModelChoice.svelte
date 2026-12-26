<script lang="ts">
  import type { SetupSpeechModel } from '$lib/api';
  import { Field, Input, OptionCards } from '@minot/ui';
  import {
    SPEECH_OFF,
    SPEECH_OTHER,
    speechChoice,
    speechModelTitle,
    type SetupDraftStore,
  } from './setupDraft.svelte';

  const GUIDE = 'https://istota.cynium.com/docs/reference/transcription/#other-models';

  interface Props {
    draft: SetupDraftStore;
    error?: string;
    botName: string;
    models: SetupSpeechModel[];
    languages: string[];
    /** The model this server's memory suggests, and that memory in MiB (0: not known). */
    suggested?: string;
    memoryMib?: number;
  }

  let { draft, error, botName, models, languages, suggested, memoryMib = 0 }: Props = $props();

  const choice = $derived(speechChoice(draft.text('speech_model'), models));
  const known = $derived(new Intl.ListFormat('en-GB', { type: 'conjunction' }).format(languages));

  function gigabytes(value: number): string {
    return `${value.toFixed(1).replace(/\.0$/, '')} GB`;
  }

  const options = $derived([
    ...models.map((model, index) => ({
      value: model.name,
      title: speechModelTitle(model.name),
      badge: model.name === suggested ? 'Recommended' : undefined,
      description: `${index === 0 ? 'The most accurate.' : 'Smaller and less accurate.'} ${gigabytes(model.download_mb / 1000)} download, ${gigabytes(model.memory_gb)} of memory while in use.`,
    })),
    {
      value: SPEECH_OTHER,
      title: 'Another model',
      description: 'A speech model from Hugging Face, for example one that knows other languages.',
    },
    {
      value: SPEECH_OFF,
      title: 'Off',
      description: `${botName} can't listen to voice messages. Nothing is downloaded.`,
    },
  ]);

  const tooLarge = $derived(
    memoryMib > 0 && choice === models[0]?.name && suggested && suggested !== choice
      ? `This server has ${gigabytes(memoryMib / 1024)} of memory. ${speechModelTitle(suggested)} is the safer choice here.`
      : undefined,
  );

  function choose(value: string) {
    if (value === choice) return;
    draft.set('speech_model', value === SPEECH_OFF ? '' : value);
  }
</script>

<section class="vstack" aria-labelledby="speech-model-title">
  <div>
    <h3 id="speech-model-title" class="title-section">Voice messages</h3>
    <p class="description">
      {botName} turns voice messages into text on this server. The model downloads after setup, and voice
      messages work once it is there.
    </p>
  </div>
  <OptionCards label="Speech model" {options} value={choice} onchange={choose}>
    {#snippet selected(value)}
      {#if value === SPEECH_OTHER}
        <Field label="Model file" description="As owner/repository/file.gguf." {error} wide>
          <Input
            monospace
            value={draft.text('speech_model') === SPEECH_OTHER ? '' : draft.text('speech_model')}
            oninput={(e) => draft.set('speech_model', e.currentTarget.value.trim() || SPEECH_OTHER)}
          />
        </Field>
        <p class="muted">
          <a href={GUIDE} target="_blank" rel="noopener noreferrer">Models that are known to work</a
          >
        </p>
      {:else if value !== SPEECH_OFF}
        <p class="muted">
          It knows {known}. {botName} usually notices other languages and tells you. When it doesn't,
          the text is wrong.
        </p>
        {#if tooLarge}
          <p class="warning" role="status">{tooLarge}</p>
        {/if}
      {/if}
    {/snippet}
  </OptionCards>
</section>

<style>
  p {
    margin: 0;
  }

  /* With the stack's own gap: a new subject, not one more checkbox row. */
  section {
    margin-top: var(--space-3);
  }

  .warning {
    color: var(--status-warn-fg);
    font-size: var(--text-xs);
  }
</style>
