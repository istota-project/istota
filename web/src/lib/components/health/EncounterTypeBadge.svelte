<script lang="ts">
  import { Badge } from '@minot/ui';
  import { ENCOUNTER_TYPES, encounterTypeLabel } from '$lib/health/encounters';

  interface Props {
    type: string;
  }

  let { type }: Props = $props();

  const kind = $derived(ENCOUNTER_TYPES.includes(type) ? type : 'other');
</script>

<span class="encounter-type type-{kind}"><Badge size="sm">{encounterTypeLabel(type)}</Badge></span>

<style>
  /* Through a wrapper rather than the badge itself, so the palette stays in
     this file's scope. */
  .encounter-type {
    display: inline-flex;
  }
  /* design-lint-allow-begin: categorical palette: the hue names the encounter
     type (visit, procedure, imaging, dental), not a severity. Folding these
     onto the status scale would make a routine visit and a screening the same
     color. The fills are tuned per hue, so the light text is given beside each
     rather than derived from a token pair. */
  .type-visit :global(.badge) {
    --badge-bg: hsla(210, 45%, 65%, 0.22);
    --badge-fg: #b6ccea;
  }
  .type-procedure :global(.badge) {
    --badge-bg: hsla(35, 60%, 60%, 0.22);
    --badge-fg: #e6b96b;
  }
  .type-screening :global(.badge) {
    --badge-bg: hsla(195, 50%, 60%, 0.22);
    --badge-fg: #9cd5ea;
  }
  .type-hospitalization :global(.badge) {
    --badge-bg: hsla(0, 55%, 60%, 0.25);
    --badge-fg: #f0a09c;
  }
  .type-er :global(.badge) {
    --badge-bg: hsla(0, 60%, 55%, 0.32);
    --badge-fg: #ff9d96;
  }
  .type-telehealth :global(.badge) {
    --badge-bg: hsla(145, 40%, 55%, 0.22);
    --badge-fg: #9bd6a6;
  }
  .type-imaging :global(.badge) {
    --badge-bg: hsla(280, 45%, 65%, 0.22);
    --badge-fg: #d0aeec;
  }
  .type-dental :global(.badge) {
    --badge-bg: hsla(185, 45%, 60%, 0.22);
    --badge-fg: #95d2dc;
  }
  :global(:root[data-theme='light']) .type-visit :global(.badge) {
    --badge-fg: #2563b0;
  }
  :global(:root[data-theme='light']) .type-procedure :global(.badge) {
    --badge-fg: #946a00;
  }
  :global(:root[data-theme='light']) .type-screening :global(.badge) {
    --badge-fg: #2563b0;
  }
  :global(:root[data-theme='light']) .type-hospitalization :global(.badge) {
    --badge-fg: #c0271d;
  }
  :global(:root[data-theme='light']) .type-er :global(.badge) {
    --badge-fg: #c0271d;
  }
  :global(:root[data-theme='light']) .type-telehealth :global(.badge) {
    --badge-fg: #15803d;
  }
  :global(:root[data-theme='light']) .type-imaging :global(.badge) {
    --badge-fg: #7c3aed;
  }
  :global(:root[data-theme='light']) .type-dental :global(.badge) {
    --badge-fg: #0d8f7e;
  }
  /* design-lint-allow-end */
</style>
