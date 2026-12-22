<script lang="ts">
  /** How a job's text differs from the text its owner approved, one diff per field. */
  import type { DroppedApproval } from '$lib/api';
  import DiffBlock from '$lib/admin/config/DiffBlock.svelte';

  let { changes }: { changes: NonNullable<DroppedApproval['changes']> } = $props();

  const FIELD_LABEL: Record<string, string> = {
    prompt: 'Prompt',
    command: 'Command',
    skill: 'Skill',
    skill_args: 'Skill arguments',
    publish_shared_kv: 'Publish target',
    publish_shared_kv_trusted: 'Publish marked trusted (1 means yes)',
    send_mail: 'Mail it sends',
    precheck: 'Precheck',
    mail_posture: 'How it answers mail',
  };
</script>

{#if changes.length === 0}
  <p>The text is back to what you approved.</p>
{/if}
{#each changes as change (change.field)}
  <div class="vstack change">
    <span class="caption">{FIELD_LABEL[change.field] ?? change.field}</span>
    <DiffBlock lines={change.lines} fileHeaders={false} />
  </div>
{/each}

<style>
  .change {
    --vstack-gap: var(--space-1);
  }
</style>
