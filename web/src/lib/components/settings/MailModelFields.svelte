<script lang="ts">
  import { onMount } from 'svelte';
  import { getMailModelChoices } from '$lib/api';
  import { AutocompleteInput, Field, FormGrid, Select } from '@minot/ui';
  import {
    effortOptions,
    effortsFor,
    filterOptions,
    listsModel,
    modelChoicesFrom,
    pickerOptions,
    valueOf,
    type ModelChoices,
  } from '$lib/components/chat/modelPicker';
  import { joinMailModel, splitMailModel } from '$lib/mail/mailModel';

  /** The model a user's mail runs on, for Settings > Email and the admin user editor. */
  interface Props {
    /** `model[:effort]`, or `''` for the default. */
    value: string;
    stored: string;
    onChange: (value: string) => void;
    label?: string;
    disabled?: boolean;
    badge?: string;
    hint?: string;
    error?: string;
  }

  let {
    value,
    stored,
    onChange,
    label = 'Model',
    disabled = false,
    badge,
    hint,
    error,
  }: Props = $props();

  let choices = $state<ModelChoices>({
    aliases: [],
    models: [],
    defaultModel: null,
    roomModel: null,
  });
  let loaded = $state(false);
  let failed = $state(false);

  const parts = $derived(splitMailModel(value));
  const savedModel = $derived(splitMailModel(stored).model);
  const options = $derived(pickerOptions(choices));
  const labels = $derived(options.map((option) => option.label));
  const filter = $derived(filterOptions(options, savedModel || null));
  const unlisted = $derived(
    loaded && !!parts.model && parts.model === savedModel && !listsModel(options, parts.model),
  );

  onMount(async () => {
    try {
      choices = modelChoicesFrom(await getMailModelChoices());
      loaded = true;
    } catch {
      failed = true;
    }
  });
</script>

<FormGrid min="14rem">
  <Field
    {label}
    {badge}
    {hint}
    {error}
    description={failed
      ? 'The list of models could not be loaded. You can still type one.'
      : undefined}
    warning={unlisted ? 'Not in your list. It stays as it is until you change it.' : undefined}
  >
    <AutocompleteInput
      bind:value={() => parts.model, (text) => onChange(joinMailModel(text, parts.effort))}
      options={labels}
      {filter}
      limit={500}
      onSelect={(picked) => onChange(joinMailModel(valueOf(options, picked), parts.effort))}
      placeholder={choices.defaultModel
        ? `Default model (${choices.defaultModel})`
        : 'Default model'}
      invalid={!!error}
      {disabled}
    />
  </Field>
  <Field label="Effort">
    <Select
      value={parts.effort}
      options={effortOptions(effortsFor(options, null, parts.model.trim()), parts.effort)}
      onValueChange={(effort) => onChange(joinMailModel(parts.model, effort))}
      ariaLabel="Effort"
      fullWidth
      disabled={disabled || !parts.model.trim()}
    />
  </Field>
</FormGrid>
