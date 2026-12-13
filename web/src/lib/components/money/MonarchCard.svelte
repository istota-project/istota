<script lang="ts">
  import { onMount } from 'svelte';
  import { base } from '$app/paths';
  import {
    Button,
    Card,
    ConfirmDialog,
    Disclosure,
    EmptyState,
    Field,
    FormModal,
    Input,
    KebabMenu,
    LoadState,
    Select,
    type KebabItem,
  } from '@minot/ui';
  import { createConfirm } from '@minot/ui/ui/confirm.svelte';
  import { createDraft } from '@minot/ui/ui/draft.svelte';
  import { formatList, parseList, parseOptionalInt } from '@minot/ui/ui/parse';
  import { notifyError, notifySuccess } from '@minot/ui/stores/notices';
  import {
    ApiError,
    createMonarchProfile,
    deleteMonarchProfile,
    getLedgers,
    getMonarchIntake,
    getMonarchProfiles,
    getMonarchTagFilters,
    replaceMonarchTagFilters,
    updateMonarchProfile,
    type MonarchIntakeState,
    type MonarchProfile,
    type MonarchProfileInput,
  } from '$lib/money/api';
  import { fieldError } from '$lib/money/categories';

  /**
   * The Monarch sync, on whichever path it takes now (`intake_mode`).
   *
   * On the profiles path, each profile books into one ledger: one line each
   * here, its lookback, accounts and include tags in the edit dialog. The
   * switch to the store has its own page. On the store path the profiles no
   * longer sync and are kept under a collapsed Old profiles.
   *
   * A profile's exclude tags are skip rules and are edited as rules, so this
   * card leaves them out and links to the rule list on Settings, Transactions,
   * opened on the tag skip rules. An edit sends
   * only the fields that changed; the include tags go through their own
   * route, which replaces both lists, so the exclude list is sent back as it
   * was read.
   */
  const NOTICE = { key: 'money:monarch-profile' };

  interface Filters {
    include: string[];
    exclude: string[];
  }

  let intake = $state<MonarchIntakeState | null>(null);
  let profiles: MonarchProfile[] = $state([]);
  let filters: Record<string, Filters> = $state({});
  let ledgers: string[] = $state([]);
  let loaded = $state(false);
  let loadError = $state('');

  // `undefined` closed, `null` adding, a profile editing it.
  let editing = $state<MonarchProfile | null | undefined>(undefined);
  let editOpen = $state(false);
  let newName = $state('');
  let errors: Record<string, string> = $state({});
  const confirmDelete = createConfirm<MonarchProfile>();
  const draft = createDraft({
    ledger: '',
    lookback_days: '',
    default_account: '',
    recategorize_account: '',
    include: '',
  });

  async function load() {
    try {
      const [current, resp] = await Promise.all([getMonarchIntake(), getMonarchProfiles()]);
      const entries = await Promise.all(
        resp.profiles.map(
          async (p) => [p.name, (await getMonarchTagFilters(p.name)).tags] as const,
        ),
      );
      intake = current;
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

  function startAdd() {
    errors = {};
    newName = '';
    draft.reset({
      ledger: ledgers[0] ?? '',
      lookback_days: '',
      default_account: '',
      recategorize_account: '',
      include: '',
    });
    editing = null;
    editOpen = true;
  }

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

  /** A 400 naming a field, or the 409 a taken name gets. */
  function refusalFor(e: unknown): { field: string; message: string } | null {
    const refusal = fieldError(e);
    if (refusal) return refusal;
    if (e instanceof ApiError && e.status === 409 && typeof e.payload?.field === 'string') {
      return { field: e.payload.field, message: e.message };
    }
    return null;
  }

  async function add() {
    errors = {};
    const name = newName.trim();
    const input: MonarchProfileInput & { name: string; ledger: string } = {
      name,
      ledger: draft.value.ledger.trim(),
    };
    if (draft.value.lookback_days.trim()) {
      const days = parseOptionalInt(draft.value.lookback_days, { min: 1 });
      if (days === undefined || days === null) {
        errors = { lookback_days: 'Enter a whole number of days, 1 or more.' };
        return false;
      }
      input.lookback_days = days;
    }
    if (draft.value.default_account.trim()) {
      input.default_account = draft.value.default_account.trim();
    }
    if (draft.value.recategorize_account.trim()) {
      input.recategorize_account = draft.value.recategorize_account.trim();
    }

    try {
      await createMonarchProfile(input);
    } catch (e) {
      const refusal = refusalFor(e);
      if (refusal) {
        errors = { [refusal.field]: refusal.message };
        return false;
      }
      throw e;
    }
    editing = undefined;
    const include = (parseList(draft.value.include) ?? []).map((t) => String(t));
    if (include.length > 0) {
      try {
        await replaceMonarchTagFilters(name, { include, exclude: [] });
      } catch (e) {
        // The profile exists now, so the form cannot be resubmitted as an add.
        const reason = e instanceof Error ? e.message : 'the request failed';
        notifyError(
          `Added profile ${name}, but its include tags were not saved: ${reason}`,
          NOTICE,
        );
        await load();
        return;
      }
    }
    notifySuccess(`Added profile ${name}`, NOTICE);
    await load();
  }

  async function remove() {
    const profile = confirmDelete.target;
    if (!profile) return;
    try {
      await deleteMonarchProfile(profile.name);
      notifySuccess(`Deleted profile ${profile.name}`, NOTICE);
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Delete failed', NOTICE);
    }
    await load();
  }

  function menu(profile: MonarchProfile): KebabItem[] {
    return [
      { label: 'Edit', onSelect: () => startEdit(profile) },
      { label: 'Delete', danger: true, onSelect: () => confirmDelete.ask(profile) },
    ];
  }

  async function save() {
    const profile = editing;
    if (profile === null) return add();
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
    editing = undefined;
    await load();
  }

  const inStore = $derived(intake?.intake_mode === 'store');

  function takesText(profile: MonarchProfile): string {
    const include = filters[profile.name]?.include ?? [];
    if (include.length === 0) return `Books into ${profile.ledger}: every transaction`;
    const tags = include.map((t) => `#${t}`).join(', ');
    return `Books into ${profile.ledger}: transactions tagged ${tags}`;
  }
</script>

{#snippet profileList()}
  {#if profiles.length === 0}
    <EmptyState size="sm">No Monarch profiles.</EmptyState>
  {:else}
    <ul class="divided-list">
      {#each profiles as profile (profile.id)}
        <li class="profile-row">
          <div class="vstack profile-text" style:--vstack-gap="0">
            <h3 class="title-card profile-name">{profile.name}</h3>
            <span class="caption">{takesText(profile)}</span>
          </div>
          <KebabMenu items={menu(profile)} ariaLabel="Actions for {profile.name}" />
        </li>
      {/each}
    </ul>
  {/if}
{/snippet}

<Card
  title="Monarch"
  description={intake && !inStore ? 'Each profile syncs Monarch into one ledger.' : undefined}
>
  {#snippet actions()}
    {#if intake && !inStore}
      <Button variant="primary" size="sm" onclick={startAdd}>Add profile</Button>
    {/if}
  {/snippet}
  <LoadState scope="card" loading={!loaded} error={loadError} onRetry={load}>
    {#if intake && inStore && !intake.connected && profiles.length === 0}
      <div class="hstack wrap card-foot">
        <p class="caption">
          Connect Monarch under Connections. The daily sync then brings its transactions in, and
          each Monarch account waits in Review until you pick the account it books against.
        </p>
        <Button variant="secondary" size="sm" href="{base}/money/settings">Connect Monarch</Button>
      </div>
    {:else if intake && inStore}
      <div class="vstack store-status" style:--vstack-gap="var(--space-1)">
        <p>Monarch syncs into the transaction store, like a file import.</p>
        <p class="caption">
          {#if intake.backfill_through}
            Older history is stored through {intake.backfill_through}.
          {:else}
            No older history is stored yet.
          {/if}
          It comes in with <code>istota money monarch backfill --since YYYY-MM-DD</code>, from the
          command line.
        </p>
      </div>
      {#if profiles.length > 0}
        <Disclosure summary="Old profiles ({profiles.length})">
          <p class="caption old-note">These no longer sync.</p>
          {@render profileList()}
        </Disclosure>
      {/if}
    {:else if intake}
      {@render profileList()}
      <div class="hstack wrap card-foot">
        <p class="caption">
          Exclude tags are skip rules on a source tag, so they are listed and edited under Rules.
        </p>
        <Button
          variant="secondary"
          size="sm"
          href="{base}/money/settings/transactions?rules=tag-skip#transaction-rules"
          >Show tag skip rules</Button
        >
      </div>
      <div class="hstack wrap card-foot">
        <p class="caption">
          Monarch can sync into the transaction store instead, classified once and booked into every
          ledger that takes it.
        </p>
        <Button variant="secondary" size="sm" href="{base}/money/settings/ledgers/monarch"
          >Move Monarch into the store…</Button
        >
      </div>
    {/if}
  </LoadState>
</Card>

{#if editing !== undefined}
  <FormModal
    bind:open={editOpen}
    title={editing ? `Edit ${editing.name}` : 'Add Monarch profile'}
    width="440px"
    submitLabel={editing ? undefined : 'Add profile'}
    canSubmit={editing ? draft.dirty : !!newName.trim() && !!draft.value.ledger}
    onSubmit={save}
    onCancel={() => (editing = undefined)}
  >
    <div class="vstack" style:--vstack-gap="var(--space-2)">
      {#if !editing}
        <Field
          label="Name"
          error={errors.name}
          description="Letters, digits, - or _, starting with a letter or digit. It cannot be changed later."
        >
          <Input
            bind:value={newName}
            placeholder="household"
            monospace
            autocomplete="off"
            invalid={!!errors.name}
          />
        </Field>
      {/if}
      <Field label="Ledger" error={errors.ledger}>
        <Select bind:value={draft.value.ledger} options={ledgerOptions} fullWidth />
      </Field>
      <Field
        label="Lookback days"
        error={errors.lookback_days}
        description={!editing || editing.lookback_days === null
          ? 'Blank uses the global setting.'
          : undefined}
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

<ConfirmDialog
  bind:open={confirmDelete.open}
  title="Delete Monarch profile"
  message="Are you sure you want to delete the profile {confirmDelete.target
    ?.name}? Monarch stops syncing into the {confirmDelete.target
    ?.ledger} ledger through it, and entries already booked stay. If no other profile books into that ledger, its Monarch account and category mappings and tag skip rules are removed too."
  confirmLabel="Delete"
  confirmVariant="danger"
  onConfirm={remove}
/>

<style>
  .profile-row {
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: var(--space-2);
  }

  .profile-text {
    min-width: 0;
  }

  .profile-name {
    margin: 0;
  }

  .store-status p,
  .card-foot p,
  .old-note {
    margin: 0;
  }

  .card-foot {
    justify-content: space-between;
  }
</style>
