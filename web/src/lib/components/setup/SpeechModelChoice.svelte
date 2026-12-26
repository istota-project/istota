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

  interface Props {
    draft: SetupDraftStore;
    error?: string;
    botName: string;
    models: SetupSpeechModel[];
    languages: string[];
  }

  let { draft, error, botName, models, languages }: Props = $props();

  const choice = $derived(speechChoice(draft.text('speech_model'), models));
  const known = $derived(new Intl.ListFormat('en', { type: 'conjunction' }).format(languages));

  function gigabytes(value: number): string {
    return `${value.toFixed(1).replace(/\.0$/, '')} GB`;
  }

  const options = $derived([
    ...models.map((model, index) => ({
      value: model.name,
      title: speechModelTitle(model.name),
      description: `${index === 0 ? 'The most accurate.' : 'Smaller, and makes more mistakes.'} ${gigabytes(model.download_mb / 1000)} to download, and ${gigabytes(model.memory_gb)} of memory while it listens.`,
    })),
    {
      value: SPEECH_OTHER,
      title: 'Another model',
      description: 'A speech model file from Hugging Face, for example for other languages.',
    },
    {
      value: SPEECH_OFF,
      title: 'Off',
      description: `${botName} can't listen to voice messages. Nothing is downloaded.`,
    },
  ]);

  function choose(value: string) {
    if (value === choice) return;
    draft.set('speech_model', value === SPEECH_OFF ? '' : value);
  }
</script>

<section class="vstack" aria-labelledby="speech-model-title">
  <div>
    <h3 id="speech-model-title" class="title-section">Voice messages</h3>
    <p class="description">
      {botName} turns voice messages into text on this server. The files are downloaded after setup, and
      voice messages are read once they are here.
    </p>
  </div>
  <OptionCards label="Speech model" {options} value={choice} onchange={choose}>
    {#snippet selected(value)}
      {#if value === SPEECH_OTHER}
        <Field
          label="Model file"
          description="As owner/repository/file.gguf. The transcription page in the documentation names two."
          {error}
        >
          <Input
            monospace
            value={draft.text('speech_model') === SPEECH_OTHER ? '' : draft.text('speech_model')}
            oninput={(e) => draft.set('speech_model', e.currentTarget.value.trim() || SPEECH_OTHER)}
          />
        </Field>
      {:else if value !== SPEECH_OFF}
        <p class="muted">
          It knows {known}. Speech in another language is usually noticed, and {botName} says so. Sometimes
          it isn't, and the text is wrong.
        </p>
      {/if}
    {/snippet}
  </OptionCards>
</section>

<style>
  p {
    margin: 0;
  }
</style>
