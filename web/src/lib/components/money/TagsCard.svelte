<script lang="ts">
  import { onMount } from 'svelte';
  import { createConfirm } from '@minot/ui/ui/confirm.svelte';
  import {
    Badge,
    Button,
    Card,
    ConfirmDialog,
    EmptyState,
    Field,
    FormModal,
    Input,
    KebabMenu,
    LoadState,
    Select,
    TextArea,
    type KebabItem,
  } from '@minot/ui';
  import { notifyError, notifySuccess, notifyWarning } from '@minot/ui/stores/notices';
  import {
    createTag,
    deleteTag,
    getTags,
    updateTag,
    type Tag,
    type TagColor,
    type TagInput,
  } from '$lib/money/api';
  import { TAG_COLOR_OPTIONS, fieldError, ruleCount } from '$lib/money/categories';

  // Tags a rule adds to a booked entry, written as `#name`. A tag a rule adds
  // cannot be deleted, only archived; the menu says so before the server
  // refuses. A rename carries the rules, routes and booked entries with it.

  const NOTICE = { key: 'money:tags' };
  const FORM_FIELDS = ['name', 'color', 'description'];

  let tags: Tag[] = $state([]);
  let loaded = $state(false);
  let loadError = $state('');

  // `undefined` closed, `null` adding, a tag editing it.
  let editing = $state<Tag | null | undefined>(undefined);
  let formOpen = $state(false);
  let name = $state('');
  let color = $state<TagColor>('neutral');
  let description = $state('');
  let errors: Record<string, string> = $state({});
  const confirmDelete = createConfirm<Tag>();

  async function load() {
    try {
      const resp = await getTags();
      tags = resp.tags;
      loadError = '';
    } catch (e) {
      loadError = e instanceof Error ? e.message : 'Failed to load tags';
    } finally {
      loaded = true;
    }
  }

  onMount(load);

  function openForm(tag: Tag | null) {
    editing = tag;
    name = tag?.name ?? '';
    color = tag?.color ?? 'neutral';
    description = tag?.description ?? '';
    errors = {};
    formOpen = true;
  }

  function closeForm() {
    formOpen = false;
    editing = undefined;
  }

  async function save() {
    errors = {};
    const input: TagInput = { name: name.trim(), color, description: description.trim() };
    try {
      if (editing) {
        const before = editing.name;
        const resp = await updateTag(editing.id, input);
        // An empty `entry` is a ledger that could not be read or written at all.
        const left = resp.entries?.left ?? [];
        const ledgersOf = (rows: typeof left) => [...new Set(rows.map((row) => row.ledger))];
        const stale = ledgersOf(left.filter((row) => row.entry !== ''));
        const unchecked = ledgersOf(left.filter((row) => row.entry === ''));
        const parts = [
          stale.length > 0 ? `entries in ${stale.join(', ')} still read #${before}` : '',
          unchecked.length > 0 ? `${unchecked.join(', ')} could not be checked` : '',
        ].filter(Boolean);
        if (parts.length > 0) {
          notifyWarning(
            `Renamed #${before} to #${resp.tag.name}, but ${parts.join(', and ')}.`,
            NOTICE,
          );
        } else {
          notifySuccess(`Saved #${resp.tag.name}`, NOTICE);
        }
      } else {
        const resp = await createTag(input);
        notifySuccess(`Added #${resp.tag.name}`, NOTICE);
      }
    } catch (e) {
      const refusal = fieldError(e);
      if (refusal && FORM_FIELDS.includes(refusal.field)) {
        errors = { [refusal.field]: refusal.message };
        return false;
      }
      throw e;
    }
    editing = undefined;
    await load();
  }

  async function setArchived(tag: Tag, archived: boolean) {
    try {
      await updateTag(tag.id, { archived });
      notifySuccess(`${archived ? 'Archived' : 'Unarchived'} #${tag.name}`, NOTICE);
      await load();
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Archive failed', NOTICE);
    }
  }

  async function remove() {
    const tag = confirmDelete.target;
    if (!tag) return;
    try {
      await deleteTag(tag.id);
      notifySuccess(`Deleted #${tag.name}`, NOTICE);
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Delete failed', NOTICE);
    }
    await load();
  }

  function menu(tag: Tag): KebabItem[] {
    const inUse = tag.rule_count > 0;
    return [
      { label: 'Edit', onSelect: () => openForm(tag) },
      tag.archived
        ? { label: 'Unarchive', onSelect: () => setArchived(tag, false) }
        : { label: 'Archive', onSelect: () => setArchived(tag, true) },
      {
        label: 'Delete',
        danger: true,
        disabled: inUse,
        title: inUse ? `Added by ${ruleCount(tag.rule_count)}. Archive it instead.` : undefined,
        onSelect: () => confirmDelete.ask(tag),
      },
    ];
  }
</script>

<Card
  title="Tags ({tags.length})"
  description="Labels a rule adds to a booked entry, written as #name. The description guides anyone choosing a tag."
>
  {#snippet actions()}
    <Button variant="primary" size="sm" onclick={() => openForm(null)} disabled={!loaded}>
      Add tag
    </Button>
  {/snippet}
  <LoadState scope="card" loading={!loaded} error={loadError} onRetry={load}>
    {#if tags.length === 0}
      <EmptyState size="sm">No tags yet.</EmptyState>
    {:else}
      <ul class="divided-list">
        {#each tags as tag (tag.id)}
          <li class="tag-row">
            <Badge variant={tag.color} uppercase={false}>#{tag.name}</Badge>
            <span class="tag-description truncate" class:muted={!tag.description}>
              {tag.description || 'No description'}
            </span>
            {#if tag.archived}
              <Badge size="sm" variant="neutral" uppercase={false}>archived</Badge>
            {/if}
            <span class="caption num">{ruleCount(tag.rule_count)}</span>
            <KebabMenu items={menu(tag)} ariaLabel="Actions for #{tag.name}" />
          </li>
        {/each}
      </ul>
    {/if}
  </LoadState>
</Card>

{#if formOpen}
  <FormModal
    bind:open={formOpen}
    title={editing ? `Edit #${editing.name}` : 'Add tag'}
    width="420px"
    canSubmit={!!name.trim()}
    onSubmit={save}
    onCancel={closeForm}
  >
    <div class="vstack" style:--vstack-gap="var(--space-2)">
      <Field
        label="Name"
        error={errors.name}
        description={editing
          ? 'Letters, digits and - _ / . only. A new name replaces the old one in rules, ledger routes and booked entries.'
          : 'Letters, digits and - _ / . only. Stored in lowercase.'}
      >
        <Input
          bind:value={name}
          placeholder="business"
          monospace
          autocomplete="off"
          invalid={!!errors.name}
        />
      </Field>
      <Field label="Color" error={errors.color}>
        <Select
          value={color}
          onValueChange={(v) => (color = v as TagColor)}
          options={TAG_COLOR_OPTIONS}
          fullWidth
          ariaLabel="Color"
        />
      </Field>
      <Field
        label="Description"
        optional
        error={errors.description}
        description="What the tag is for, such as the business or project it marks."
      >
        <TextArea bind:value={description} rows={3} maxlength={500} />
      </Field>
    </div>
  </FormModal>
{/if}

<ConfirmDialog
  bind:open={confirmDelete.open}
  title="Delete tag"
  message="Are you sure you want to delete #{confirmDelete.target
    ?.name}? Entries already booked keep the tag."
  confirmLabel="Delete"
  confirmVariant="danger"
  onConfirm={remove}
/>

<style>
  .tag-row {
    display: flex;
    align-items: center;
    gap: var(--space-2);
  }

  .tag-description {
    flex: 1 1 auto;
    font-size: var(--text-sm);
  }
</style>
