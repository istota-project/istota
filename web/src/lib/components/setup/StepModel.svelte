<script lang="ts">
  import type { SetupCheckResult, SetupModelDefaults } from '$lib/api';
  import { Button, OptionCards, SecretField } from '@minot/ui';
  import SetupCheckResultLine from './SetupCheckResult.svelte';
  import SetupMore from './SetupMore.svelte';
  import {
    MODEL_TIERS,
    runSetupCheck,
    setupService,
    type SetupDraftStore,
    type SetupService,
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

  const OPTIONS = [
    {
      value: 'anthropic',
      title: 'Anthropic API key',
      description: 'Pay Anthropic for what Istota uses. The quickest to set up.',
      badge: 'Recommended',
    },
    {
      value: 'openrouter',
      title: 'OpenRouter API key',
      description: 'Pay OpenRouter, and choose from models by several companies.',
    },
    {
      value: 'subscription',
      title: 'Claude subscription',
      description: 'Use your Claude Pro or Max plan. Takes longer to finish setting up.',
    },
  ];

  const KEY_PAGES: Record<'anthropic' | 'openrouter', string> = {
    anthropic: 'https://console.anthropic.com/settings/keys',
    openrouter: 'https://openrouter.ai/settings/keys',
  };

  // The page mounts this once the draft is loaded, so the first answer is the
  // saved one; a card then changes it.
  // svelte-ignore state_referenced_locally
  let service = $state<SetupService>(setupService(draft, models));
  let testing = $state(false);
  let result = $state<SetupCheckResult | null>(null);
  let testErrors = $state<Record<string, string>>({});

  const shown = $derived({ ...errors, ...testErrors });

  function forget() {
    result = null;
    testErrors = {};
    offerSkip = false;
  }

  function choose(next: SetupService) {
    if (next === 'anthropic' || next === 'openrouter') {
      draft.set('brain_kind', 'native');
      const url = models?.[next].base_url ?? '';
      // One service's key and models are no use to another.
      if (draft.has('native_base_url') && draft.text('native_base_url') !== url) {
        draft.clearSecret('native_api_key');
        draft.set('native_model', models?.[next].model ?? '');
        for (const { field } of MODEL_TIERS) draft.set(field, '');
      }
      draft.set('native_base_url', url);
      draft.setDefault('native_model', models?.[next].model ?? '');
    } else {
      draft.set('brain_kind', 'claude_code');
    }
    forget();
  }

  // Once, when the screen opens: an untouched screen starts on the first card.
  function open() {
    if (!draft.has('brain_kind')) choose('anthropic');
  }
  open();

  function edited(field: string, value: string) {
    if (field === 'native_api_key') draft.setSecret(field, value);
    else draft.set(field, value);
    forget();
  }

  /** Save what the screen holds and test it. True when it connected. */
  async function test(): Promise<boolean> {
    testing = true;
    forget();
    // Cleared on the Models screen, which a test from here cannot fix.
    if ((service === 'anthropic' || service === 'openrouter') && !draft.text('native_model')) {
      draft.set('native_model', models?.[service].model ?? '');
    }
    try {
      ({ result, fields: testErrors } = await runSetupCheck(draft, 'model'));
    } finally {
      testing = false;
    }
    const passed = !!result?.ok;
    offerSkip = !passed;
    return passed;
  }

  /** Before Next: an API key is tested unless its test already passed. */
  export async function beforeNext(): Promise<boolean> {
    if (service === 'subscription' || result?.ok) return true;
    return test();
  }
</script>

<div class="vstack">
  <p>Istota needs an AI service to think with. Choose how you will pay for it.</p>
  <OptionCards
    label="AI service"
    options={OPTIONS}
    value={service}
    onchange={(value) => {
      service = value as SetupService;
      choose(service);
    }}
  >
    {#snippet selected(value)}
      {#if value === 'subscription'}
        <div class="vstack">
          <p class="muted">
            Run <code>claude setup-token</code> on a computer with Claude Code installed, sign in, and
            paste the token it prints. It can't be tested here: finishing setup takes several minutes
            longer while Istota installs Claude Code, and the token is first used after that.
          </p>
          <SecretField
            label="Claude Code token"
            configured={draft.isSet('claude_code_oauth_token')}
            value={draft.text('claude_code_oauth_token')}
            error={shown.claude_code_oauth_token}
            onValueChange={(v) => draft.setSecret('claude_code_oauth_token', v)}
          />
        </div>
      {:else}
        {@const keyService = value as 'anthropic' | 'openrouter'}
        <div class="vstack">
          <SecretField
            label={keyService === 'anthropic' ? 'Anthropic API key' : 'OpenRouter API key'}
            configured={draft.isSet('native_api_key')}
            value={draft.text('native_api_key')}
            error={shown.native_api_key}
            onValueChange={(v) => edited('native_api_key', v)}
          />
          <p class="muted">
            <a href={KEY_PAGES[keyService]} target="_blank" rel="noopener noreferrer"
              >Get a key from {keyService === 'anthropic' ? 'Anthropic' : 'OpenRouter'}</a
            >
          </p>
          <div class="test-row">
            <Button variant="secondary" loading={testing} loadingLabel="Testing…" onclick={test}
              >Test</Button
            >
          </div>
          <SetupCheckResultLine {result} />
        </div>
      {/if}
    {/snippet}
  </OptionCards>
  {#if service === 'own'}
    <p class="muted">
      This install uses a server of your own, at {draft.text('native_base_url')}. Next keeps it.
    </p>
    <SecretField
      label="The server's API key"
      configured={draft.isSet('native_api_key')}
      value={draft.text('native_api_key')}
      error={shown.native_api_key}
      onValueChange={(v) => edited('native_api_key', v)}
    />
    <SetupCheckResultLine {result} />
  {/if}
  <SetupMore open={draft.isSet('anthropic_listing_key')}>
    <SecretField
      label="Key for listing Anthropic models (optional)"
      hint="A key used only to list Anthropic's models, so a new model shows up without an update. Create it in an Anthropic Console workspace with a spend limit of zero. Leave it empty to use the list Istota ships."
      configured={draft.isSet('anthropic_listing_key')}
      value={draft.text('anthropic_listing_key')}
      error={shown.anthropic_listing_key}
      onValueChange={(v) => draft.setSecret('anthropic_listing_key', v)}
    />
  </SetupMore>
</div>

<style>
  p {
    margin: 0;
  }

  .test-row {
    display: flex;
  }
</style>
