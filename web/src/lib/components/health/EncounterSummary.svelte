<script lang="ts">
  import { base } from '$app/paths';
  import { formatDate } from '@minot/ui/dateFormat';
  import type { Encounter } from '$lib/api';
  import { encounterTitle, encounterWho } from '$lib/health/encounters';
  import EncounterTypeBadge from './EncounterTypeBadge.svelte';

  interface Props {
    encounter: Encounter;
  }

  let { encounter }: Props = $props();
</script>

<!-- The visit a record belongs to, inside that record's own card. -->
<div>
  <div class="hstack wrap">
    <a class="link-quiet title-card" href="{base}/health/history/encounter?id={encounter.id}"
      >{encounterTitle(encounter)}</a
    >
    <EncounterTypeBadge type={encounter.encounter_type} />
  </div>
  <p class="caption">
    {[formatDate(encounter.encounter_date), encounterWho(encounter)].filter(Boolean).join(' · ')}
  </p>
</div>
