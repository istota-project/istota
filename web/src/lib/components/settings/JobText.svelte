<script lang="ts">
  // Reads no user context: a signed-out page shows a job's text through this too.
  import type { NetworkJob } from '$lib/api';
  import HiddenCharactersNotice from './HiddenCharactersNotice.svelte';

  let { job }: { job: NetworkJob } = $props();
</script>

<HiddenCharactersNotice hidden={job.hidden_characters} />
{#if job.precheck}
  <p>Runs this first, and runs the prompt only when it finds something:</p>
  <pre class="job-text">{job.precheck}</pre>
{/if}
{#if job.prompt}<pre class="job-text">{job.prompt}</pre>{/if}
{#if job.command}<pre class="job-text">{job.command}</pre>{/if}
{#if job.skill}<pre class="job-text">{job.skill} {job.skill_args}</pre>{/if}
{#if job.publish_shared_kv}
  <p>
    Publishes its answer to shared content other users' briefings can read, as <code
      >{job.publish_shared_kv}</code
    >{job.publish_shared_kv_trusted ? ', marked trusted' : ''}.
  </p>
{/if}
{#if job.send_mail === 'policy'}
  <p>Asks that its mail follow your Sending mail setting while it runs limited.</p>
{/if}
{#if job.mail_posture_effective === 'correspondent'}
  <p>
    Answers mail as a correspondent: no memory, files or notes; only the message that triggered it.
  </p>
{:else if job.mail_posture === 'owner' && job.mail_posture_default === 'correspondent'}
  <p>Answers mail with your full context loaded, including your memory and files.</p>
{/if}

<style>
  .job-text {
    margin: 0;
    max-height: 16rem;
    overflow: auto;
    white-space: pre-wrap;
    overflow-wrap: anywhere;
    font-size: var(--text-sm);
  }
</style>
