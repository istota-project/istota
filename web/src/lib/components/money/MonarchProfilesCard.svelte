<script lang="ts">
  import { onMount } from 'svelte';
  import { Button, Card, EmptyState, Field, FormModal, Input, LoadState, Select } from '@minot/ui';
  import { createDraft } from '@minot/ui/ui/draft.svelte';
  import { formatList, parseList, parseOptionalInt } from '@minot/ui/ui/parse';
  import { notifySuccess } from '@minot/ui/stores/notices';
  import {
    getLedgers,
    getMonarchProfiles,
    getMonarchTagFilters,
    replaceMonarchTagFilters,
    updateMonarchProfile,
    type MonarchProfile,
    type MonarchProfileInput,
  } from '$lib/money/api';
  import { fieldError } from '$lib/money/categories';

  /**
   * The Monarch sync profiles: which ledger each one books into, how far back
   * it looks, its two accounts and the tags that select what it syncs.
   *
   * A profile's exclude tags are skip rules and are edited as rules, so this
   * card leaves them out and points at the rule list instead. An edit sends
   * only the fields that changed; the include tags go through their own
   * route, which replaces both lists, so the exclude list is sent back as it
   * was read.
   */
  interface Props {
    /** Show the rule list's tag skip rules. */
    onShowTagSkips?: () => void;
  }

  let { onShowTagSkips }: Props = $props();

  const NOTICE = { key: 'money:monarch-profile' };

  interface Filters {
    include: string[];
    exclude: string[];
  }

  let profiles: MonarchProfile[] = $state([]);
  let filters: Record<string, Filters> = $state({});
  let ledgers: string[] = $state([]);
  let loaded = $state(false);
  let loadError = $state('');

  let editing: MonarchProfile | null = $state(null);
  let editOpen = $state(false);
  let errors: Record<string, string> = $state({});
  const draft = createDraft({
    ledger: '',
    lookback_days: '',
    default_account: '',
    recategorize_account: '',
    include: '',
  });

  async function load() {
    try {
      const resp = await getMonarchProfiles();
      const entries = await Promise.all(
        resp.profiles.map(
          async (p) => [p.name, (await getMonarchTagFilters(p.name)).tags] as const,
        ),
      );
      profiles = resp.profiles;
      filters = Object.fromEntries(entries);
      loadError = '';
    } catch (e) {
      loadError = e instanceof Error ? e.message : 'Failed to load Monarch profiles';
    } finally {
      loaded = true;
    }
  }

  onMount(async () => {
    load();
    try {
      ledgers = await getLedgers();
    } catch {
      ledgers = [];
    }
  });

  const ledgerOptions = $derived.by(() => {
    const names = [...ledgers];
    const current = draft.value.ledger;
    if (current && !names.some((l) => l.toLowerCase() === current.toLowerCase())) {
      names.push(current);
    }
    return names.map((name) => ({ value: name, label: name }));
  });

  function startEdit(profile: MonarchProfile) {
    errors = {};
    draft.reset({
      ledger: profile.ledger,
      lookback_days: profile.lookback_days === null ? '' : String(profile.lookback_days),
      default_account: profile.default_account ?? '',
      recategorize_account: profile.recategorize_account ?? '',
      include: formatList(filters[profile.name]?.include ?? []),
    });
    editing = profile;
    editOpen = true;
  }

  async function save() {
    const profile = editing;
    if (!profile) return;
    errors = {};
    const changed = draft.changed();
    const patch: MonarchProfileInput = {};
    if (changed.ledger !== undefined) patch.ledger = changed.ledger.trim();
    if (changed.lookback_days !== undefined) {
      const days = parseOptionalInt(changed.lookback_days, { min: 1 });
      if (days === undefined || days === null) {
        errors = { lookback_days: 'Enter a whole number of days, 1 or more.' };
        return false;
      }
      patch.lookback_days = days;
    }
    if (changed.default_account !== undefined) {
      patch.default_account = changed.default_account.trim();
    }
    if (changed.recategorize_account !== undefined) {
      patch.recategorize_account = changed.recategorize_account.trim();
    }

    try {
      if (Object.keys(patch).length > 0) await updateMonarchProfile(profile.name, patch);
    } catch (e) {
      const refusal = fieldError(e);
      if (refusal) {
        errors = { [refusal.field]: refusal.message };
        return false;
      }
      throw e;
    }
    if (changed.include !== undefined) {
      const include = (parseList(changed.include) ?? []).map((t) => String(t));
      await replaceMonarchTagFilters(profile.name, {
        include,
        exclude: filters[profile.name]?.exclude ?? [],
      });
    }
    notifySuccess(`Saved profile ${profile.name}`, NOTICE);
    editing = null;
    await load();
  }

  function inherited(value: string | null): string {
    return value ? value : '';
  }
</script>

<Card
  title="Monarch profiles"
  description="Each profile syncs Monarch into one ledger. A blank account or lookback uses the global Monarch setting."
>
  <LoadState scope="card" loading={!loaded} error={loadError} onRetry={load}>
    {#if profiles.length === 0}
      <EmptyState size="sm">No Monarch profiles.</EmptyState>
    {:else}
      <ul class="divided-list">
        {#each profiles as profile (profile.id)}
          {@const include = filters[profile.name]?.include ?? []}
          <li class="profile-row">
            <div class="profile-head">
              <h3 class="title-card profile-name">{profile.name}</h3>
              <Button variant="secondary" size="sm" onclick={() => startEdit(profile)}>
                Edit {profile.name}
              </Button>
            </div>
            <dl class="kv profile-facts">
              <dt>Ledger</dt>
              <dd>{profile.ledger}</dd>
              <dt>Lookback</dt>
              <dd>
                {#if profile.lookback_days !== null}
                  <span class="num">{profile.lookback_days}</span> days
                {:else}
                  <span class="muted">global setting</span>
                {/if}
              </dd>
              <dt>Default account</dt>
              <dd>
                {#if inherited(profile.default_account)}
                  <code class="code-chip">{profile.default_account}</code>
                {:else}
                  <span class="muted">global setting</span>
                {/if}
              </dd>
              <dt>Recategorize account</dt>
              <dd>
                {#if inherited(profile.recategorize_account)}
                  <code class="code-chip">{profile.recategorize_account}</code>
                {:else}
                  <span class="muted">global setting</span>
                {/if}
              </dd>
              <dt>Include tags</dt>
              <dd>
                {#if include.length > 0}
                  {include.map((t) => `#${t}`).join(' ')}
                {:else}
                  <span class="muted">every transaction</span>
                {/if}
              </dd>
              <dt>Recategorized</dt>
              <dd>
                <span class="num">{profile.recategorized}</span>
                {profile.recategorized === 1 ? 'transaction' : 'transactions'}
              </dd>
            </dl>
          </li>
        {/each}
      </ul>
    {/if}
    <div class="hstack wrap exclude-note">
      <p class="caption">
        Exclude tags are skip rules on a source tag, so they are listed and edited under Rules.
      </p>
      {#if onShowTagSkips}
        <Button variant="secondary" size="sm" onclick={onShowTagSkips}>Show tag skip rules</Button>
      {/if}
    </div>
  </LoadState>
</Card>

{#if editing}
  <FormModal
    bind:open={editOpen}
    title="Edit {editing.name}"
    width="440px"
    canSubmit={draft.dirty}
    onSubmit={save}
    onCancel={() => (editing = null)}
  >
    <div class="vstack" style:--vstack-gap="var(--space-2)">
      <Field label="Ledger" error={errors.ledger}>
        <Select bind:value={draft.value.ledger} options={ledgerOptions} fullWidth />
      </Field>
      <Field
        label="Lookback days"
        error={errors.lookback_days}
        description={editing.lookback_days === null ? 'Blank uses the global setting.' : undefined}
      >
        <Input
          bind:value={draft.value.lookback_days}
          inputmode="numeric"
          invalid={!!errors.lookback_days}
        />
      </Field>
      <Field
        label="Default account"
        error={errors.default_account}
        description="Where a Monarch account with no mapping books. Blank uses the global setting."
      >
        <Input
          bind:value={draft.value.default_account}
          monospace
          autocomplete="off"
          invalid={!!errors.default_account}
        />
      </Field>
      <Field
        label="Recategorize account"
        error={errors.recategorize_account}
        description="Where an entry moves when its include tag is removed in Monarch. Blank uses the global setting."
      >
        <Input
          bind:value={draft.value.recategorize_account}
          monospace
          autocomplete="off"
          invalid={!!errors.recategorize_account}
        />
      </Field>
      <Field
        label="Include tags"
        description="Only transactions with one of these Monarch tags sync. Comma or one per line; blank syncs every transaction."
      >
        <Input bind:value={draft.value.include} autocomplete="off" />
      </Field>
    </div>
  </FormModal>
{/if}

<style>
  .profile-row {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
  }

  .profile-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: var(--space-2);
  }

  .profile-name {
    margin: 0;
  }

  .profile-facts {
    font-size: var(--text-sm);
  }

  .exclude-note {
    margin-top: var(--space-2);
  }

  .exclude-note p {
    margin: 0;
  }
</style>
