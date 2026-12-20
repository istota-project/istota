<script lang="ts">
  import {
    addNetworkGrant,
    approveNetworkJobMail,
    AuthError,
    dismissNetworkRefusal,
    removeNetworkGrant,
    setNetworkJobAccess,
    type NetworkSubject,
  } from '$lib/api';
  import DiffBlock from '$lib/admin/config/DiffBlock.svelte';
  import { policyLabel } from '$lib/mail/outboundPolicy';
  import {
    ACCESS_NAME,
    ACCESS_REQUESTS,
    UNBOUNDED_SKILLS,
    accessBadge,
    entryKind,
    entryWords,
    orderEntries,
    skillOf,
  } from '$lib/settings/jobState';
  import { getCurrentUser } from '$lib/userContext';
  import {
    Alert,
    Badge,
    Button,
    Card,
    ConfirmDialog,
    Disclosure,
    Field,
    Input,
    Timestamp,
    ToggleGroup,
  } from '@minot/ui';
  import { notifyError } from '@minot/ui/stores/notices';
  import { createConfirm } from '@minot/ui/ui/confirm.svelte';
  import DeclaredRequests from './DeclaredRequests.svelte';
  import GrantSkillDialog from './GrantSkillDialog.svelte';
  import HiddenCharactersNotice from './HiddenCharactersNotice.svelte';
  import JobAccessDialog from './JobAccessDialog.svelte';
  import JobText from './JobText.svelte';
  import RequestEntry from './RequestEntry.svelte';

  let {
    title,
    subject,
    showJobText = true,
    nextRunAt = null,
    externalSkills,
    sendingMail = null,
    onChanged,
  }: {
    title: string;
    subject: NetworkSubject;
    /** Off where the page around the card already shows it. The approval still does. */
    showJobText?: boolean;
    /** Null for anything the scheduler is not firing. */
    nextRunAt?: string | null;
    externalSkills: string[];
    /** The owner's Sending mail setting as it resolves, which an approved job follows. */
    sendingMail?: string | null;
    onChanged: () => void | Promise<void>;
  } = $props();

  const identity = getCurrentUser();

  const JOB_REQUESTS = new Set([...ACCESS_REQUESTS, 'mail']);
  type Access = 'limited' | 'public' | 'open';
  const ACCESS_OPTIONS = [
    { value: 'limited', label: 'Limited' },
    { value: 'public', label: 'Public' },
    { value: 'open', label: 'Full access' },
  ];
  const ACCESS_RANK: Record<string, number> = { limited: 0, public: 1, open: 2 };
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

  const job = $derived(subject.job);
  const stateBadge = $derived(accessBadge(subject));
  // DeclaredRequests shows what the job's CRON.md asks for; this card keeps what a run was
  // refused. A row from an older backend has no origin and reads as refused.
  const isDeclared = (row: { origin?: string }) => row.origin === 'declared';
  const hostRefusals = $derived(
    orderEntries(
      subject.refused.filter((row) => !JOB_REQUESTS.has(row.entry) && !isDeclared(row)),
      (row) => row.entry,
    ),
  );
  const accessRefusals = $derived(
    subject.refused.filter((row) => ACCESS_REQUESTS.has(row.entry) && !isDeclared(row)),
  );
  const asksOpen = $derived(accessRefusals.some((row) => row.entry === 'open'));
  const asksPublic = $derived(accessRefusals.some((row) => row.entry === 'public'));
  const reasked = $derived(subject.refused.filter((row) => row.dropped_approval));
  const explains = (entry: string) => reasked.some((row) => row.entry === entry);
  const offeredSkills = $derived(externalSkills.filter((name) => !subject.skills.includes(name)));
  const access = $derived<Access>(subject.by_default ?? subject.state);
  // A job with open egress already follows the setting, so only a limited one asks.
  const asksToSend = $derived(job?.send_mail === 'policy');
  const mailApplies = $derived(asksToSend && access === 'limited');
  const mailRequest = $derived(subject.refused.find((row) => row.entry === 'mail') ?? null);
  const settingName = $derived(
    sendingMail ? policyLabel(sendingMail) : 'your Sending mail setting',
  );

  let host = $state('');
  let hostError = $state('');
  let busy = $state(false);

  const grantSkill = createConfirm<string>();
  const approveMail = createConfirm<true>();
  const approve = createConfirm<Exclude<Access, 'limited'>>();

  function failed(e: unknown) {
    if (e instanceof AuthError) identity.expireSession();
    else notifyError((e as Error).message || 'That could not be saved.');
  }

  async function run(work: () => Promise<unknown>) {
    if (busy) return;
    busy = true;
    try {
      await work();
      await onChanged();
    } catch (e) {
      failed(e);
    } finally {
      busy = false;
    }
  }

  function add(entry: string) {
    const skill = skillOf(entry);
    if (skill !== null && UNBOUNDED_SKILLS.has(skill)) {
      grantSkill.ask(skill);
      return;
    }
    void run(() => addNetworkGrant(subject.subject, entry));
  }

  async function addHost(event: SubmitEvent) {
    event.preventDefault();
    const entry = host.trim();
    if (!entry || busy) return;
    busy = true;
    hostError = '';
    try {
      await addNetworkGrant(subject.subject, entry);
      host = '';
      await onChanged();
    } catch (e) {
      if (e instanceof AuthError) identity.expireSession();
      else if ((e as { field?: string }).field === 'entry') hostError = (e as Error).message;
      else notifyError((e as Error).message || 'That could not be saved.');
    } finally {
      busy = false;
    }
  }

  function choose(next: Access) {
    if (!job) return;
    if (next !== 'limited') {
      approve.ask(next);
      return;
    }
    setAccess('limited', job.digest);
  }

  function setAccess(next: Access, digest: string) {
    void run(async () => {
      try {
        await setNetworkJobAccess(subject.subject, next, digest);
      } catch (e) {
        // An approval can be gone though the file could not change, or the text moved.
        await onChanged();
        throw e;
      }
    });
  }

  function approveRequest(entry: string, digest: string) {
    if (entry === 'mail') {
      void run(() => approveNetworkJobMail(subject.subject, digest));
      return;
    }
    setAccess(entry as Access, digest);
  }

  async function confirmMail() {
    if (!job) return;
    try {
      await approveNetworkJobMail(subject.subject, job.digest);
    } catch (e) {
      await onChanged();
      throw e;
    }
    await onChanged();
  }

  /** The next run falls short of what this request's approval gave it. */
  function runsBelow(entry: string): boolean {
    if (entry === 'mail') return false;
    return Boolean(nextRunAt) && !job?.waiting && ACCESS_RANK[access] < ACCESS_RANK[entry];
  }
</script>

<Card {title}>
  {#snippet status()}
    <Badge size="sm" variant={stateBadge.variant} title={stateBadge.title}>{stateBadge.label}</Badge
    >
  {/snippet}

  {#if subject.by_default === 'public'}
    <p class="caption">
      Your operator lets a job asking for public access run without approval. It has open web and
      holds nothing private. Its text is not reviewed, so read it if you did not write it.
    </p>
  {:else if subject.by_default === 'open'}
    <p class="caption">
      Your operator lets scheduled jobs run with no approval: your browser profile, every skill, web
      fetches from any public host, and mail to anyone. The hosts listed here are what its shell
      commands can reach; the rest of the list applies only if that changes.
    </p>
  {:else if subject.state === 'open'}
    <p class="caption">
      This job runs as it did before, with your browser profile and every skill. It can fetch from
      any public host, and its shell commands reach the hosts listed here.
    </p>
  {:else if subject.state === 'public'}
    <p class="caption">This job has open web and holds nothing private.</p>
  {:else}
    <p class="caption">
      This reaches only what is listed here and the services Istota is set up with.
    </p>
  {/if}

  {#if job && showJobText}
    <Disclosure summary="Job text"><JobText {job} /></Disclosure>
  {/if}

  {#if job?.waiting}
    <Alert appearance="inline" variant="warn">
      This one-time job will not run until you approve
      {#if subject.waiting_on.length > 0}
        {#each orderEntries(subject.waiting_on, (entry) => entry) as entry, index (entry)}{index > 0
            ? ', '
            : ''}<span class:mono={entryKind(entry) === 'host'}>{entryWords(entry)}</span>{/each}.
      {:else if job.reach === 'full'}
        full access.
      {:else}
        public access.
      {/if}
      Removing it from CRON.md cancels it.
    </Alert>
  {/if}

  {#each reasked as row (row.entry)}
    {@const record = row.dropped_approval}
    {#if record}
      <Alert appearance="inline" variant="warn">
        {ACCESS_NAME[row.entry]}
        {record.carried_over ? 'was carried over from an upgrade on' : 'was approved on'}
        <Timestamp value={record.approved_at} format="datetime" /> for an earlier version of this job's
        text. The text changed on
        <Timestamp value={record.text_changed_at} format="datetime" />, so it needs approving again.
        {#if runsBelow(row.entry)}
          Its next run, on <Timestamp value={nextRunAt} format="datetime" />, will run
          {access === 'public' ? 'with public access' : 'limited'}.
        {/if}
      </Alert>
      {#if record.changes === null}
        <p class="caption">
          This text is too long to compare here. Choose the access below to read it in full.
        </p>
      {:else}
        {#if record.changes.length === 0}
          <p>The text is back to what you approved.</p>
        {/if}
        {#each record.changes as change (change.field)}
          <div class="vstack change">
            <span class="caption">{FIELD_LABEL[change.field] ?? change.field}</span>
            <DiffBlock lines={change.lines} fileHeaders={false} />
          </div>
        {/each}
        {#if job?.settable}
          <!-- The diff shows changed lines only, and this approves the whole text. -->
          <HiddenCharactersNotice hidden={job.hidden_characters} diffOnly />
          <div>
            <Button size="sm" disabled={busy} onclick={() => approveRequest(row.entry, job.digest)}
              >Approve this text for {ACCESS_NAME[row.entry].toLowerCase()}</Button
            >
          </div>
        {/if}
      {/if}
    {/if}
  {/each}

  {#if asksOpen && !explains('open')}<p>This job asked for full access.</p>{/if}
  {#if asksPublic && !explains('public')}<p>This job asks for public access.</p>{/if}

  {#if job?.settable}
    <Field
      label="Access"
      description="Saved as this job's reach in CRON.md. Limited leaves any hosts below in place."
    >
      <ToggleGroup
        label="Access"
        options={ACCESS_OPTIONS.map((option) => ({ ...option, disabled: busy }))}
        bind:value={() => access, () => {}}
        onValueChange={(next) => choose(next as Access)}
      />
    </Field>
  {/if}

  {#if job && mailApplies}
    <div class="vstack mail">
      <h3>Mail</h3>
      {#if job.mail_approved}
        <p>
          This job sends mail under your Sending mail setting ({settingName}). Editing its text asks
          again.
        </p>
        <div>
          <Button
            size="sm"
            variant="secondary"
            disabled={busy}
            onclick={() => run(() => removeNetworkGrant(subject.subject, `mail:${job.digest}`))}
            >Hold its mail again</Button
          >
        </div>
      {:else}
        <p>
          This job may send mail under your Sending mail setting ({settingName}). Without this,
          every mail it writes waits for you.
        </p>
        {#if !explains('mail')}
          <div class="hstack wrap">
            <Button size="sm" disabled={busy} onclick={() => approveMail.ask(true)}
              >Let it send mail</Button
            >
            {#if mailRequest}
              <Button
                variant="secondary"
                size="sm"
                disabled={busy}
                ariaLabel="Dismiss mail"
                onclick={() => run(() => dismissNetworkRefusal(subject.subject, 'mail'))}
                >Dismiss request</Button
              >
            {/if}
          </div>
        {/if}
      {/if}
    </div>
  {:else if asksToSend && access !== 'limited'}
    <p class="caption">
      This job asks to send mail under your Sending mail setting, which it already does with
      {access === 'public' ? 'public' : 'full'} access.
    </p>
  {/if}

  {#if asksOpen || asksPublic}
    <div class="hstack wrap">
      {#each accessRefusals as row (row.entry)}
        <Button
          variant="secondary"
          size="sm"
          disabled={busy}
          ariaLabel="Dismiss {row.entry}"
          onclick={() => run(() => dismissNetworkRefusal(subject.subject, row.entry))}
          >Dismiss request</Button
        >
      {/each}
    </div>
  {/if}

  <DeclaredRequests {subject} {onChanged} bind:busy />

  {#if hostRefusals.length > 0}
    <h3>Refused while running</h3>
    <Alert appearance="inline" variant="warn">
      A page it reads can make it ask for a host, and this job's file did not name these. Add one
      only if you expect it to use that host.
    </Alert>
    <ul class="divided-list">
      {#each hostRefusals as row (row.entry)}
        <li class="entry-row">
          <RequestEntry entry={row.entry} />
          <span class="hstack">
            <Button
              size="sm"
              variant="secondary"
              disabled={busy}
              ariaLabel="Add {row.entry}"
              onclick={() => add(row.entry)}>Add</Button
            >
            <Button
              size="sm"
              variant="secondary"
              disabled={busy}
              ariaLabel="Dismiss {row.entry}"
              onclick={() => run(() => dismissNetworkRefusal(subject.subject, row.entry))}
              >Dismiss</Button
            >
          </span>
        </li>
      {/each}
    </ul>
  {/if}

  {#if subject.hosts.length > 0 || subject.skills.length > 0}
    <h3>Approved</h3>
    <ul class="divided-list">
      {#each subject.skills as name (name)}
        <li class="entry-row">
          <RequestEntry entry="skill:{name}" />
          <Button
            size="sm"
            variant="secondary"
            disabled={busy}
            ariaLabel="Remove skill {name}"
            onclick={() => run(() => removeNetworkGrant(subject.subject, `skill:${name}`))}
            >Remove</Button
          >
        </li>
      {/each}
      {#each subject.hosts as entry (entry)}
        <li class="entry-row">
          <RequestEntry {entry} />
          <Button
            size="sm"
            variant="secondary"
            disabled={busy}
            ariaLabel="Remove {entry}"
            onclick={() => run(() => removeNetworkGrant(subject.subject, entry))}>Remove</Button
          >
        </li>
      {/each}
    </ul>
  {/if}

  <form class="vstack" onsubmit={addHost} novalidate>
    <Field
      label="Add a host"
      description="An exact name such as news.example.com, which also serves anyone else's account on a shared platform. An internal service takes host:port, such as 192.168.1.10:8080, if this deployment allows it."
      error={hostError}
    >
      <Input bind:value={host} monospace autocomplete="off" invalid={Boolean(hostError)} />
    </Field>
    <div>
      <Button type="submit" size="sm" variant="secondary" disabled={busy || !host.trim()}
        >Add host</Button
      >
    </div>
  </form>

  {#if offeredSkills.length > 0}
    <Disclosure summary="Add a skill">
      <div class="hstack wrap">
        {#each offeredSkills as name (name)}
          <Button
            size="sm"
            variant="secondary"
            disabled={busy}
            ariaLabel="Add skill {name}"
            onclick={() => add(`skill:${name}`)}>{name}</Button
          >
        {/each}
      </div>
    </Disclosure>
  {/if}
</Card>

<GrantSkillDialog request={grantSkill} subject={subject.subject} {onChanged} />

<ConfirmDialog
  bind:open={approveMail.open}
  title="Let this job send mail"
  confirmLabel="Approve"
  busyLabel="Saving…"
  confirmVariant="danger"
  onConfirm={confirmMail}
>
  {#snippet body()}
    <div class="vstack">
      <p>
        Its mail follows your Sending mail setting ({settingName}) instead of all waiting for you.
        Mail it writes to anyone the setting does not hold goes out without asking.
      </p>
      <p>You are approving this exact text. Editing it drops the approval.</p>
      {#if job}<JobText {job} />{/if}
    </div>
  {/snippet}
</ConfirmDialog>

<JobAccessDialog request={approve} subject={subject.subject} {job} {onChanged} />

<style>
  .entry-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: var(--space-2);
  }

  .change {
    --vstack-gap: var(--space-1);
  }

  .mail {
    --vstack-gap: var(--space-2);
  }
</style>
