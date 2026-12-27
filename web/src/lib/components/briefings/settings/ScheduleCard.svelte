<script lang="ts">
  import type { Snippet } from 'svelte';
  import { Alert, Badge, Button, Card } from '@minot/ui';
  import ScheduleText from './ScheduleText.svelte';

  /**
   * When a briefing runs and where it goes, read-only, for a personal and a
   * group briefing alike. Edit opens the caller's dialog; the switch saves at
   * once, since a new briefing starts switched off.
   */
  let {
    cron,
    timezone = '',
    enabled,
    held,
    disabled = false,
    switching = false,
    switchable = true,
    alerts,
    facts,
    onToggle,
    onEdit,
  }: {
    cron: string;
    /** Named where the schedule keeps one clock for several people. */
    timezone?: string;
    enabled: boolean;
    /** Paused by an administrator, which only an administrator can lift. */
    held: boolean;
    disabled?: boolean;
    switching?: boolean;
    /** False where there is no saved schedule to switch yet. */
    switchable?: boolean;
    alerts?: Snippet;
    /** The `dt` and `dd` pairs under the schedule. */
    facts: Snippet;
    onToggle: () => void;
    onEdit: () => void;
  } = $props();
</script>

<Card title="Schedule and delivery">
  {#snippet status()}
    {#if held}<Badge variant="warn">Paused</Badge>
    {:else if enabled}<Badge variant="success">On</Badge>
    {:else}<Badge variant="neutral">Off</Badge>{/if}
  {/snippet}
  {#snippet actions()}
    {#if switchable}
      <Button
        variant="secondary"
        size="sm"
        disabled={disabled || held}
        loading={switching}
        loadingLabel={enabled ? 'Turning off…' : 'Turning on…'}
        onclick={onToggle}>{enabled ? 'Turn off' : 'Turn on'}</Button
      >
    {/if}
    <Button variant="secondary" size="sm" {disabled} onclick={onEdit}>Edit</Button>
  {/snippet}
  {#if held}
    <Alert title="Paused by an administrator" variant="warn">
      This briefing will not run until an administrator resumes it.
    </Alert>
  {/if}
  {@render alerts?.()}
  <dl class="kv">
    <dt>Runs</dt>
    <dd><ScheduleText {cron} />{timezone ? `, ${timezone}` : ''}</dd>
    {@render facts()}
  </dl>
</Card>
