<script lang="ts">
  import { Chip, Input } from '@minot/ui';
  import type { Tag } from '$lib/money/api';

  /**
   * A list of tag names: typed (Enter or a comma adds one) or picked from the
   * existing unarchived tags. A name no tag has yet is kept, and the server
   * creates the tag when the rule holding it is saved. The caller's `Field`
   * shows the error, so a bad name is reported through `onError`. A caller
   * calls `flush()` before it saves.
   */
  interface Props {
    value: string[];
    tags: Tag[];
    invalid?: boolean;
    onError: (message: string | null) => void;
  }

  let { value = $bindable(), tags, invalid = false, onError }: Props = $props();

  const TAG_RE = /^[a-z0-9][a-z0-9\-_/.]{0,63}$/;

  let draft = $state('');
  let input: HTMLInputElement | undefined = $state();

  const suggestions = $derived.by(() => {
    const typed = draft.trim().toLowerCase().replace(/^#/, '');
    return tags
      .filter((t) => !t.archived && !value.includes(t.name))
      .filter((t) => !typed || t.name.includes(typed))
      .slice(0, 8);
  });

  function add(raw: string): boolean {
    const name = raw.trim().toLowerCase().replace(/^#/, '');
    if (!name) return true;
    if (!TAG_RE.test(name)) {
      onError('tags may contain letters, digits and - _ / . only');
      return false;
    }
    onError(null);
    if (!value.includes(name)) value = [...value, name];
    draft = '';
    return true;
  }

  /**
   * Adds a name typed but not yet entered, so a save does not drop it.
   * False when that name is refused; the error is reported as for Enter.
   */
  export function flush(): boolean {
    return add(draft);
  }

  function remove(name: string) {
    value = value.filter((t) => t !== name);
    keepFocus();
  }

  // A clicked chip leaves the DOM, and the dialog's focus trap would then
  // send focus, and the scroll, back to its first field.
  function keepFocus() {
    input?.focus();
  }

  function onkeydown(e: KeyboardEvent) {
    // Enter would submit the dialog's form; here it adds the tag instead.
    if (e.key === 'Enter' || e.key === ',') {
      e.preventDefault();
      add(draft);
    }
  }
</script>

<div class="vstack" style:--vstack-gap="var(--space-2)">
  <Input
    bind:value={draft}
    bind:ref={input}
    placeholder={value.length > 0 ? 'Add another tag' : 'Add a tag'}
    autocomplete="off"
    aria-label="Add a tag"
    {invalid}
    {onkeydown}
  />
  {#if value.length > 0}
    <div class="hstack wrap chip-row">
      {#each value as name (name)}
        <Chip size="xs" removable onremove={() => remove(name)} removeLabel="Remove tag {name}"
          >#{name}</Chip
        >
      {/each}
    </div>
  {/if}
  {#if suggestions.length > 0}
    <div class="hstack wrap chip-row">
      <span class="caption">Existing:</span>
      {#each suggestions as tag (tag.id)}
        <Chip
          size="xs"
          title={tag.description || undefined}
          onclick={() => {
            add(tag.name);
            keepFocus();
          }}>#{tag.name}</Chip
        >
      {/each}
    </div>
  {/if}
</div>

<style>
  .chip-row {
    align-items: center;
    gap: var(--space-1);
  }
</style>
