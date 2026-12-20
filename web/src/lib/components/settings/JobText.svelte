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
  <div class="job-block">
    <span class="micro-label">{t('page.job_text.label_precheck', 'Runs first')}</span>
    <p class="caption">
      {t(
        'page.job_text.precheck',
        'Runs this first, and runs the prompt only when it finds something:',
      )}
    </p>
    <pre class="job-code">{job.precheck}</pre>
  </div>
{/if}
{#if job.prompt}
  <div class="job-block">
    <span class="micro-label">{t('page.job_text.label_prompt', 'Prompt')}</span>
    <div class="job-prose">{job.prompt}</div>
  </div>
{/if}
{#if job.command}
  <div class="job-block">
    <span class="micro-label">{t('page.job_text.label_command', 'Command')}</span>
    <pre class="job-code">{job.command}</pre>
  </div>
{/if}
{#if job.skill}
  <div class="job-block">
    <span class="micro-label">{t('page.job_text.label_skill', 'Skill')}</span>
    <pre class="job-code">{job.skill} {job.skill_args}</pre>
  </div>
{/if}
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
  /* A panel of its own, so the text the job runs is never read as one more entry in
     the list of what it asks for. */
  .job-block {
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
    min-width: 0;
    padding: var(--space-2) var(--space-3);
    background: var(--surface-raised);
    border: 1px solid var(--border-default);
    border-radius: var(--radius-sm);
  }
  .job-block .caption {
    margin: 0;
  }
  .job-prose,
  .job-code {
    margin: 0;
    max-height: 16rem;
    overflow: auto;
    white-space: pre-wrap;
    overflow-wrap: anywhere;
    font-size: var(--text-sm);
  }
  /* A prompt is prose the model reads, so it is set in the body face. */
  .job-prose {
    line-height: var(--leading-normal);
    color: var(--text-primary);
  }
</style>
