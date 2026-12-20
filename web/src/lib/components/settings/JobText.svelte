<script lang="ts">
  // Reads no user context: the signed-out job approval page shows a job's text through
  // this too, and passes its translator as `t`; Settings passes none and stays English.
  import { around, english, type T } from '$lib/i18n/strings';
  import HiddenCharactersNotice from './HiddenCharactersNotice.svelte';

  /** The fields this draws: `NetworkJob`'s, or the approval page's narrower view of one. */
  interface ShownJob {
    prompt: string;
    command: string;
    skill: string;
    skill_args: string;
    publish_shared_kv: string;
    hidden_characters: boolean;
    publish_shared_kv_trusted?: boolean;
    send_mail?: string;
    precheck?: string;
    mail_posture?: string;
    mail_posture_effective?: string;
    mail_posture_default?: string;
  }

  let { job, t = english }: { job: ShownJob; t?: T } = $props();

  const publishes = $derived(
    around(
      job.publish_shared_kv_trusted
        ? t(
            'page.job_text.publishes_trusted',
            'Publishes its answer to shared content other users’ briefings can read, as {name}, marked trusted.',
          )
        : t(
            'page.job_text.publishes',
            'Publishes its answer to shared content other users’ briefings can read, as {name}.',
          ),
      'name',
    ),
  );
</script>

<HiddenCharactersNotice hidden={job.hidden_characters} {t} />
{#if job.precheck}
  <p>
    {t(
      'page.job_text.precheck',
      'Runs this first, and runs the prompt only when it finds something:',
    )}
  </p>
  <pre class="job-text">{job.precheck}</pre>
{/if}
{#if job.prompt}<pre class="job-text">{job.prompt}</pre>{/if}
{#if job.command}<pre class="job-text">{job.command}</pre>{/if}
{#if job.skill}<pre class="job-text">{job.skill} {job.skill_args}</pre>{/if}
{#if job.publish_shared_kv}
  <p>{publishes[0]}<code>{job.publish_shared_kv}</code>{publishes[1]}</p>
{/if}
{#if job.send_mail === 'policy'}
  <p>
    {t(
      'page.job_text.send_mail_policy',
      'Asks that its mail follow your Sending mail setting while it runs limited.',
    )}
  </p>
{/if}
{#if job.mail_posture_effective === 'correspondent'}
  <p>
    {t(
      'page.job_text.correspondent',
      'Answers mail as a correspondent: no memory, files or notes; only the message that triggered it.',
    )}
  </p>
{:else if job.mail_posture === 'owner' && job.mail_posture_default === 'correspondent'}
  <p>
    {t(
      'page.job_text.owner',
      'Answers mail with your full context loaded, including your memory and files.',
    )}
  </p>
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
