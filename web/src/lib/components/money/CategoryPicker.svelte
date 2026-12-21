<script lang="ts">
  import { AutocompleteInput } from '@minot/ui';
  import type { Category, CategoryKind } from '$lib/money/api';
  import { NEW_CATEGORY, categoryChoices, filterCategoryChoices } from '$lib/money/categories';

  /**
   * A searchable category picker, shared by the classify dialog and the rule
   * editor: `AutocompleteInput` over `categorySelectOptions`, so a long list is
   * typed into rather than scrolled. The text maps back to an id the way the
   * location Wifi-zone picker does it.
   */
  interface Props {
    categories: Category[];
    selectedId: number | null;
    kind?: '' | CategoryKind;
    invalid?: boolean;
    /** Only where the enclosing Field's label does not reach the input. */
    ariaLabel?: string;
    /** What picking no category means here; a split part's is "Same as transaction". */
    noneLabel?: string;
    onChange: (id: number | null) => void;
    /** "New category…" was picked. */
    onNew: () => void;
  }

  let {
    categories,
    selectedId,
    kind = '',
    invalid = false,
    ariaLabel,
    noneLabel,
    onChange,
    onNew,
  }: Props = $props();

  const choices = $derived(categoryChoices(categories, { selectedId, kind, noneLabel }));
  const selectedText = $derived.by(() => {
    const value = selectedId === null ? '' : String(selectedId);
    for (const [text, v] of choices.valueOf) if (v === value) return text;
    return '';
  });

  let query = $state('');
  $effect(() => {
    query = selectedText;
  });

  function choose(text: string) {
    const value = choices.valueOf.get(text);
    if (value === undefined || value === NEW_CATEGORY) {
      query = selectedText;
      if (value === NEW_CATEGORY) onNew();
      return;
    }
    const id = value === '' ? null : Number(value);
    if (id !== selectedId) onChange(id);
  }

  // Leaving the field without picking: text that names a choice exactly counts
  // as picking it; anything else goes back to the selected category rather
  // than leaving text that names nothing.
  function commit(text: string) {
    const typed = text.trim().toLowerCase();
    const exact = choices.labels.find(
      (l) => l.toLowerCase() === typed && choices.valueOf.get(l) !== NEW_CATEGORY,
    );
    if (exact) choose(exact);
    else query = selectedText;
  }
</script>

<AutocompleteInput
  bind:value={query}
  options={choices.labels}
  filter={(_, q) => filterCategoryChoices(choices, q, selectedText)}
  limit={choices.labels.length}
  placeholder={noneLabel ?? 'Search categories'}
  {invalid}
  {ariaLabel}
  onSelect={choose}
  onCommit={commit}
/>
