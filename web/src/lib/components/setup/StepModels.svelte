<script lang="ts">
  import {
    getSetupModels,
    type SetupCheckResult,
    type SetupModelDefaults,
    type SetupModelInfo,
  } from '$lib/api';
  import { AutocompleteInput, Field } from '@minot/ui';
  import SetupCheckResultLine from './SetupCheckResult.svelte';
  import {
    MODEL_TIERS,
    listedModel,
    modelPrice,
    runSetupCheck,
    setupService,
    tierModelId,
    type SetupDraftStore,
  } from './setupDraft.svelte';

  interface Props {
    draft: SetupDraftStore;
    errors: Record<string, string>;
    /** Each API-key service's address and default model, from `/state`. */
    models?: SetupModelDefaults;
    /** Set when a test failed, so the page offers "Continue without testing". */
    offerSkip?: boolean;
  }

  let { draft, errors, models, offerSkip = $bindable(false) }: Props = $props();

  const service = $derived(setupService(draft, models));

  let list = $state<SetupModelInfo[]>([]);
  let result = $state<SetupCheckResult | null>(null);
  let testErrors = $state<Record<string, string>>({});
  /** The main model was changed here, so its last test was of another one. */
  let changed = false;

  const shown = $derived({ ...errors, ...testErrors });
  const ids = $derived(list.map((m) => m.id));

  // Once, when the screen opens. The list only fills in suggestions and
  // prices, so nothing waits for it.
  function open() {
    if (service !== 'anthropic' && service !== 'openrouter') return;
    draft.setDefault('native_model', models?.[service].model ?? '');
    getSetupModels(service)
      .then((found) => (list = found))
      .catch(() => (list = []));
  }
  open();

  /** What a model is used for, then what it costs where the service says. */
  function caption(use: string, id: string): string {
    const price = modelPrice(listedModel(list, id));
    return price ? `${use} ${price}.` : use;
  }

  /** A typing slip shows here rather than in the first task that fails. */
  function unlisted(id: string): string | undefined {
    if (!id || list.length === 0 || listedModel(list, id)) return undefined;
    return 'Not in the list of models Istota has for this service. Check the name.';
  }

  function edited(field: string, value: string) {
    draft.set(field, value);
    if (field !== 'native_model') return;
    changed = true;
    result = null;
    testErrors = {};
    offerSkip = false;
  }

  /** Before Next: a main model changed here is tested, as the AI service
   *  screen tested the one before it. */
  export async function beforeNext(): Promise<boolean> {
    if (!changed || result?.ok) return true;
    ({ result, fields: testErrors } = await runSetupCheck(draft, 'model'));
    offerSkip = !result.ok;
    return result.ok;
  }
</script>

{#snippet modelField(label: string, field: string, use: string, placeholder?: string)}
  {@const model = draft.text(field)}
  {@const id = field === 'native_model' ? model.trim() : tierModelId(model)}
  <Field {label} description={caption(use, id)} warning={unlisted(id)} error={shown[field]} wide>
    <AutocompleteInput
      value={model}
      options={ids}
      {placeholder}
      monospace
      invalid={!!shown[field]}
      onValueChange={(v) => edited(field, v)}
    />
  </Field>
{/snippet}

<div class="vstack">
  {#if service === 'subscription'}
    <p>
      Your Claude plan covers the models. Istota uses Haiku for small decisions, Sonnet for
      background work, and Opus where a room or a scheduled job asks for it. There is nothing to
      choose here.
    </p>
  {:else}
    <p>
      One model does everything unless you give a kind of work its own.
      {service === 'own' ? '' : 'Prices are the ones the service lists, and they can change.'}
    </p>
    {@render modelField('Main model', 'native_model', 'Answers you and does most of the work.')}
    <SetupCheckResultLine {result} />
    {#each MODEL_TIERS as tier (tier.field)}
      {@render modelField(tier.title, tier.field, tier.use, 'Same as the main model')}
    {/each}
  {/if}
</div>

<style>
  p {
    margin: 0;
  }
</style>
