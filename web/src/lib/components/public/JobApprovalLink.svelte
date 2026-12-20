<script lang="ts">
  /**
   * A scheduled job's approval link (`job_approval`, #1336), signed out: what
   * `routes/(public)/secret` renders once the address's token turns out to be one.
   *
   * The view (`getJobApproval`) brings one job's open declared requests: its name,
   * schedule and next run, every entry, the unbounded skills, a raised reach, the
   * job's whole text and the set digest that Approve all and Deny all post back,
   * so a set or text that moved in between refuses rather than deciding something
   * nobody read. The page is the confirmation, as the held-mail review page is:
   * everything the Settings dialog would show is on it before either button, so
   * there is no second dialog. The reader may never have seen the text, which is
   * why it is always shown. Every value is a text node.
   *
   * A dead link says nothing about the job behind it: an unknown token, a used,
   * expired or superseded one, and a set the link was not issued for get the same
   * words, so a guess learns nothing.
   *
   * Every fixed string goes through `t` with its English beside its id, and the
   * job's text through `JobText`'s and `HiddenCharactersNotice`'s own ids, with
   * the same `t`. An answer that knows the link's user carries `lang` and the
   * page's `strings`; the page keeps the last ones it got.
   */
  import { onMount } from 'svelte';
  import { base } from '$app/paths';
  import { Alert, Button, PageLoading, Timestamp } from '@minot/ui';
  import type { DateFormatOptions } from '@minot/ui/dateFormat';
  import PublicPage from '$lib/components/public/PublicPage.svelte';
  import CronSchedule from '$lib/components/settings/CronSchedule.svelte';
  import JobText from '$lib/components/settings/JobText.svelte';
  import RequestEntry from '$lib/components/settings/RequestEntry.svelte';
  import { orderEntries, ENTRY_LABELS, type EntryLabels } from '$lib/settings/jobState';
  import { translator, type Strings } from '$lib/i18n/strings';
  import { answerJobApproval, getJobApproval, type JobApproval } from '$lib/publicApi';

  type Variant = 'info' | 'warn' | 'danger' | 'success';
  interface Notice {
    /** The page's heading, and with the bot's name its tab title. */
    heading: string;
    variant: Variant;
    body: string;
    /** A second, quieter line. */
    after?: string;
    /** The label of a button that reads the job again, when one helps. */
    reload?: string;
  }

  interface Props {
    /** The link's token, from the page's address. */
    token: string;
  }

  let { token }: Props = $props();

  // The next run as the jobs list and the chat card show it, in the reader's zone.
  const NEXT_RUN: DateFormatOptions = {
    weekday: 'short',
    day: 'numeric',
    month: 'short',
    hour: '2-digit',
    minute: '2-digit',
  };

  let loading = $state(true);
  let outcome = $state('');
  /** Whether the outcome answers Approve all or Deny all rather than the page load. */
  let answered = $state(false);
  let busy = $state<'approve' | 'deny' | null>(null);
  let botName = $state('Istota');
  let mark = $state<string | null>(null);
  let csrf = $state('');
  let job = $state<JobApproval | null>(null);
  /** The job's name an answer was about, kept for the result's words. */
  let answeredName = $state('');
  /** A refusal's fixed sentence from the server. */
  let refusal = $state('');
  let expires = $state('');
  let lang = $state<string | undefined>(undefined);
  let strings = $state<Strings | undefined>(undefined);
  const t = $derived(translator(strings));

  /** Take an answer's language, when it carries one; keep the last otherwise. */
  function adopt(answer: { lang?: string; strings?: Strings }) {
    if (answer.strings) {
      strings = answer.strings;
      lang = answer.lang;
    }
  }

  /** The words a request is drawn with: a raised reach, and the kind before a skill or a host. */
  const entryLabels: EntryLabels = $derived({
    ...ENTRY_LABELS,
    open: t('page.job_approval.access_open', 'Full access'),
    public: t('page.job_approval.access_public', 'Public access'),
    skill: t('page.job_approval.kind_skill', 'Skill'),
    host: t('page.job_approval.kind_host', 'Host'),
  });

  function notice(state: string): Notice {
    const readAgain = t('page.job_approval.read_again', 'Read it again');
    const tryAgain = t('page.job_approval.try_again', 'Try again');
    const closePage = t('page.job_approval.close_page', 'You can close this page.');
    switch (state) {
      case 'approved':
        return {
          heading: t('page.job_approval.approved_heading', 'Network access approved'),
          variant: 'success',
          body: t('page.job_approval.approved_body', '“{job}” may now use what it asked for.', {
            job: answeredName,
          }),
          after: closePage,
        };
      case 'denied':
        return {
          heading: t('page.job_approval.denied_heading', 'Requests denied'),
          variant: 'success',
          body: t(
            'page.job_approval.denied_body',
            '“{job}” runs without what it asked for. Nothing was approved.',
            { job: answeredName },
          ),
          after: closePage,
        };
      case 'decided':
        return {
          heading: t('page.job_approval.decided_heading', 'Nothing left to approve'),
          variant: 'info',
          body: answered
            ? t(
                'page.job_approval.decided_answered',
                'Its requests were answered somewhere else before this answer arrived. Nothing was changed here.',
              )
            : t(
                'page.job_approval.decided_body',
                'Its requests were already approved or denied. There is nothing more to do here.',
              ),
        };
      case 'dead':
        return {
          heading: t('page.job_approval.dead_heading', 'This link can’t be used'),
          variant: 'warn',
          body: t(
            'page.job_approval.dead_body',
            'It was already used, it has expired, or the job changed since it was sent.',
          ),
          after: t(
            'page.job_approval.dead_after',
            'If the job is still waiting, decide it from the notification bell or in Settings, under Scheduled jobs.',
          ),
        };
      case 'other_account':
        return {
          heading: t(
            'page.job_approval.other_account_heading',
            'This link belongs to another account',
          ),
          variant: 'warn',
          body: t(
            'page.job_approval.other_account_body',
            'Sign out first, or open the link where you are not signed in.',
          ),
        };
      case 'changed':
        return {
          heading: t('page.job_approval.changed_heading', 'This job changed'),
          variant: 'warn',
          body: t(
            'page.job_approval.changed_body',
            'Its requests or its text changed after this link was sent, so nothing was approved or denied. Decide what it asks now in Settings, under Scheduled jobs.',
          ),
        };
      case 'refused':
        return {
          heading: t('page.job_approval.refused_heading', 'Nothing was approved'),
          variant: 'warn',
          body:
            refusal ||
            t(
              'page.job_approval.refused_body',
              'One of its requests is not one this deployment allows.',
            ),
          after: t(
            'page.job_approval.refused_after',
            'Nothing was denied either, and this link still works. Decide each request on its own in Settings, under Scheduled jobs.',
          ),
          reload: readAgain,
        };
      case 'expired':
      case 'forbidden':
      case 'invalid_request':
        return {
          heading: t('page.job_approval.interrupted_heading', 'This page was interrupted'),
          variant: 'warn',
          body: t(
            'page.job_approval.interrupted_body',
            'Nothing was approved or denied. Read the job again and answer from there.',
          ),
          reload: readAgain,
        };
      case 'unreachable':
        return {
          heading: t('page.job_approval.unreachable_heading', 'Couldn’t reach {bot_name}', {
            bot_name: botName,
          }),
          variant: 'danger',
          body: answered
            ? t(
                'page.job_approval.unreachable_answered',
                'The answer may not have arrived. Read the job again to see whether it is still waiting.',
              )
            : t('page.job_approval.unreachable_body', 'Check the connection and try again.'),
          reload: answered ? readAgain : tryAgain,
        };
      default:
        return {
          heading: t('page.job_approval.error_heading', 'Something went wrong'),
          variant: 'danger',
          body: answered
            ? t(
                'page.job_approval.error_answered',
                'Read the job again to see whether it is still waiting.',
              )
            : t('page.job_approval.error_body', 'Try again in a moment.'),
          reload: answered ? readAgain : tryAgain,
        };
    }
  }

  async function load() {
    loading = true;
    answered = false;
    refusal = '';
    if (!token) {
      outcome = 'dead';
      loading = false;
      return;
    }
    const view = await getJobApproval(token);
    adopt(view);
    botName = view.bot_name ?? botName;
    mark = view.mark ?? null;
    csrf = view.csrf ?? '';
    job = view.state === 'pending' && view.job_approval ? view.job_approval : null;
    expires = view.expires ?? '';
    outcome = job ? 'pending' : view.state === 'pending' ? 'error' : view.state;
    loading = false;
  }

  async function answer(action: 'approve' | 'deny') {
    if (!job || busy) return;
    busy = action;
    const result = await answerJobApproval(token, action, job.set_digest, csrf);
    busy = null;
    adopt(result);
    answeredName = job.name;
    refusal = result.state === 'refused' ? (result.message ?? '') : '';
    answered = true;
    outcome = result.state;
  }

  onMount(() => {
    void load();
  });

  const shown = $derived(outcome && outcome !== 'pending' ? notice(outcome) : null);
  const heading = $derived(
    shown
      ? shown.heading
      : t('page.job_approval.pending_heading', 'A scheduled job asks for network access'),
  );
  const settingsHref = $derived(job ? `${base}/settings/jobs?job=${job.job_id}` : '');
</script>

{#if loading}
  <PageLoading />
{:else}
  <PublicPage {botName} {mark} title={heading} {t} {lang} wide>
    {#if shown}
      <!-- No title and no actions: the page heading names the state, and an
           Alert given either draws a head row that would sit empty here. -->
      <Alert variant={shown.variant} role={answered ? 'status' : 'note'}>
        {#snippet children()}
          <p class="notice-body">{shown.body}</p>
          {#if shown.after}<p class="notice-after">{shown.after}</p>{/if}
        {/snippet}
      </Alert>
      {#if shown.reload}
        <div class="link-actions control-row">
          <Button variant="primary" size="md" onclick={load}>{shown.reload}</Button>
        </div>
      {/if}
    {:else if job}
      <dl class="kv job-summary">
        <dt>{t('page.job_approval.job', 'Job')}</dt>
        <dd class="job-name">{job.name}</dd>
        <dt>{t('page.job_approval.schedule', 'Schedule')}</dt>
        <dd><CronSchedule cron={job.cron} /></dd>
        {#if job.next_run_at}
          <dt>{t('page.job_approval.next_run', 'Next run')}</dt>
          <dd><Timestamp value={job.next_run_at} format="datetime" options={NEXT_RUN} /></dd>
        {/if}
      </dl>

      <section class="job-section">
        <h2 class="micro-label">{t('page.job_approval.asks_for', 'It asks for')}</h2>
        <ul class="entries list-reset divided-list">
          {#each orderEntries(job.entries, (entry) => entry) as entry (entry)}
            <li><RequestEntry {entry} labels={entryLabels} /></li>
          {/each}
        </ul>
        {#if job.unbounded.length > 0}
          <Alert appearance="inline" variant="warn">
            {t(
              'page.job_approval.unbounded',
              'With {skills}, it can send what it holds to any host a page or a command names, and no host list applies.',
              { skills: job.unbounded.join(', ') },
            )}
          </Alert>
        {/if}
        {#if job.reach === 'open'}
          <Alert appearance="inline" variant="warn">
            {t(
              'page.job_approval.reach_open',
              'Full access is unbounded. This text runs with your browser profile and every skill, and can send what it reads to any public host.',
            )}
          </Alert>
        {:else if job.reach === 'public'}
          <Alert appearance="inline" variant="info">
            {t(
              'page.job_approval.reach_public',
              'With public access it runs with open web and nothing private: no memory, no files, no credentials and no room notes.',
            )}
          </Alert>
        {/if}
      </section>

      <section class="job-section">
        <h2 class="micro-label">{t('page.job_approval.text_heading', 'What it runs')}</h2>
        <p class="caption">
          {t(
            'page.job_approval.text_caption',
            'Approving grants everything listed above to this exact text. Editing the text drops the approval.',
          )}
        </p>
        <JobText job={job.job} {t} />
      </section>

      <div class="link-actions control-row">
        <Button
          variant="danger"
          size="md"
          loading={busy === 'approve'}
          loadingLabel={t('page.job_approval.approving', 'Approving…')}
          disabled={busy === 'deny'}
          onclick={() => answer('approve')}
          >{t('page.job_approval.approve_all', 'Approve all')}</Button
        >
        <Button
          variant="secondary"
          size="md"
          loading={busy === 'deny'}
          loadingLabel={t('page.job_approval.denying', 'Denying…')}
          disabled={busy === 'approve'}
          onclick={() => answer('deny')}>{t('page.job_approval.deny_all', 'Deny all')}</Button
        >
      </div>
      {#if expires}
        <p class="caption">
          {t('page.job_approval.expires', 'This link works once, until {expires}.', { expires })}
        </p>
      {/if}
      {#if job.signed_in}
        <p class="caption">
          <a href={settingsHref}
            >{t('page.job_approval.settings_link', 'Decide each request on its own in Settings')}</a
          >
        </p>
      {/if}
    {/if}
  </PublicPage>
{/if}

<style>
  .notice-body {
    margin: 0;
    overflow-wrap: anywhere;
  }
  .notice-after {
    margin: var(--space-2) 0 0;
    color: var(--text-secondary);
  }
  .job-summary {
    margin: 0;
  }
  .job-name {
    font-weight: var(--weight-semibold);
    overflow-wrap: anywhere;
  }
  .job-section {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
    min-width: 0;
  }
  .job-section :global(p) {
    margin: 0;
  }
  .entries {
    overflow-wrap: anywhere;
  }
  .link-actions {
    display: flex;
    flex-wrap: wrap;
    gap: var(--space-2);
  }
  /* The thumb height of the other link pages' buttons, at one weight per row. */
  .link-actions :global(button) {
    flex: 1 1 10rem;
    min-height: var(--touch-comfort);
  }
</style>
