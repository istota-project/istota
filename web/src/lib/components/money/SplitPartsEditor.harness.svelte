<script lang="ts">
  import { untrack } from 'svelte';
  import type { SplitPart } from '$lib/money/api';
  import { formToParts, partsToForm } from '$lib/money/splits';
  import { REVIEW_CATEGORIES } from './reviewFixtures';
  import SplitPartsEditor from './SplitPartsEditor.svelte';

  // The editor bound the way the classify dialog binds it, with what it
  // would send shown beside it.
  let {
    initial,
    amount = null,
    errors = {},
  }: { initial: SplitPart[]; amount?: string | null; errors?: Record<string, string> } = $props();

  let parts = $state(untrack(() => partsToForm(initial)));
</script>

<SplitPartsEditor
  bind:parts
  categories={REVIEW_CATEGORIES}
  tagOptions={[{ value: 'business', label: '#business' }]}
  ledgers={['main', 'studio']}
  {amount}
  {errors}
  onNewCategory={() => {}}
/>

<output data-testid="sent">{JSON.stringify(formToParts(parts))}</output>
