<script lang="ts">
  import {
    addNetworkGrant,
    approveNetworkJobMail,
    AuthError,
    decideNetworkDeclared,
    dismissNetworkRefusal,
    removeNetworkGrant,
    setNetworkJobAccess,
    type NetworkSubject,
  } from '$lib/api';
  import DiffBlock from '$lib/admin/config/DiffBlock.svelte';
  import { policyLabel } from '$lib/mail/outboundPolicy';
  import { accessBadge } from '$lib/settings/jobState';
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

  // Each of these reaches past anything a host list bounds: the browser and the
  // devbox send wherever a page or a command says.
  const UNBOUNDED_SKILLS = new Set(['browse', 'devbox']);
  const ACCESS_REQUESTS = new Set(['open', 'public']);
  const JOB_REQUESTS = new Set([...ACCESS_REQUESTS, 'mail']);
  type Access = 'limited' | 'public' | 'open';
  const ACCESS_OPTIONS = [
    { value: 'limited', label: 'Limited' },
    { value: 'public', label: 'Public' },
    { value: 'open', label: 'Full access' },
  ];
  const ACCESS_RANK: Record<string, number> = { limited: 0, public: 1, open: 2 };
  const ACCESS_NAME: Record<string, string> = {
    public: 'Public access',
    open: 'Full access',
    mail: 'Sending mail under your setting',
  };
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
  // What the job's CRON.md asks for is apart from what a run was refused, where a page
  // may have chosen the name: only the first can be approved all at once. A row from an
  // older backend has no origin and reads as refused.
  const isDeclared = (row: { origin?: string }) => row.origin === 'declared';
  const declared = $derived(
    subject.refused.filter((row) => isDeclared(row) && row.entry !== 'mail'),
  );
  const declaredAccess = $derived(declared.find((row) => ACCESS_REQUESTS.has(row.entry)) ?? null);
  const declaredUnbounded = $derived(
    declared
      .map((row) => skillOf(row.entry))
      .filter((name): name is string => name !== null && UNBOUNDED_SKILLS.has(name)),
  );
  const hostRefusals = $derived(
    subject.refused.filter((row) => !JOB_REQUESTS.has(row.entry) && !isDeclared(row)),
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
  const approveAll = createConfirm<true>();
  const approve = createConfirm<Exclude<Access, 'limited'>>();
  const needsApproval = $derived(
    Boolean(approve.target && job && job.needs_approval[approve.target]),
  );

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

  function skillOf(entry: string): string | null {
    return entry.startsWith('skill:') ? entry.slice('skill:'.length) : null;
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

  async function confirmSkill() {
    const skill = grantSkill.target;
    if (!skill) return;
    await addNetworkGrant(subject.subject, `skill:${skill}`);
    await onChanged();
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

  function entryLabel(entry: string): string {
    return ACCESS_NAME[entry] ?? entry;
  }

  function approveDeclared(entry: string) {
    if (ACCESS_REQUESTS.has(entry)) choose(entry as Access);
    else add(entry);
  }

  async function confirmApproveAll() {
    const entries = declared.map((row) => row.entry);
    try {
      await decideNetworkDeclared(subject.subject, 'approve', entries, job?.digest ?? '');
    } catch (e) {
      // The set or the text may have moved. Show what the job asks for now.
      await onChanged();
      throw e;
    }
    await onChanged();
  }

  function denyAll() {
    const entries = declared.map((row) => row.entry);
    void run(() => decideNetworkDeclared(subject.subject, 'deny', entries, ''));
  }

  async function confirmAccess() {
    const kind = approve.target;
    if (!kind || !job) return;
    try {
      await setNetworkJobAccess(subject.subject, kind, job.digest);
    } catch (e) {
      // The text may have moved. Show what it says now under the refusal.
      await onChanged();
      throw e;
    }
    await onChanged();
  }
</script>

{#snippet hiddenCharacters(diffOnly: boolean)}
  {#if job?.hidden_characters}
    <Alert appearance="inline" variant="warn">
      This text holds characters a browser does not draw. Where it is shown here they are spelled
      out as <code>{'\\u{…}'}</code>, and the job reads them as part of its text.
      {#if diffOnly}The changes above may not include them: choose the access below to read the
        whole text.{/if}
    </Alert>
  {/if}
{/snippet}

{#snippet jobText()}
  {#if job}
    {@render hiddenCharacters(false)}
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
        Answers mail as a correspondent: no memory, files or notes; only the message that triggered
        it.
      </p>
    {:else if job.mail_posture === 'owner' && job.mail_posture_default === 'correspondent'}
      <p>Answers mail with your full context loaded, including your memory and files.</p>
    {/if}
  {/if}
{/snippet}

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
    <Disclosure summary="Job text">{@render jobText()}</Disclosure>
  {/if}

  {#if job?.waiting}
    <Alert appearance="inline" variant="warn">
      This one-time job will not run until you approve
      {#if subject.waiting_on.length > 0}
        <span class="mono">{subject.waiting_on.join(', ')}</span>.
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
          {@render hiddenCharacters(true)}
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

  {#if declared.length > 0}
    <div class="section-head">
      <h3>Declared by this job</h3>
      {#if declared.length > 1}
        <span class="hstack">
          <Button size="sm" disabled={busy} onclick={() => approveAll.ask(true)}>Approve all</Button
          >
          <Button size="sm" variant="secondary" disabled={busy} onclick={denyAll}>Deny all</Button>
        </span>
      {/if}
    </div>
    <p class="caption">
      Its entry in CRON.md asks for these, and it runs without them until you decide. Approve what
      you expect it to need.
    </p>
    <ul class="divided-list">
      {#each declared as row (row.entry)}
        <li class="entry-row">
          <span class="entry-name" class:mono={!ACCESS_REQUESTS.has(row.entry)}
            >{entryLabel(row.entry)}</span
          >
          <span class="hstack">
            <Button
              size="sm"
              variant="secondary"
              disabled={busy}
              ariaLabel="Approve {entryLabel(row.entry)}"
              onclick={() => approveDeclared(row.entry)}>Approve</Button
            >
            <Button
              size="sm"
              variant="secondary"
              disabled={busy}
              ariaLabel="Deny {entryLabel(row.entry)}"
              onclick={() => run(() => dismissNetworkRefusal(subject.subject, row.entry))}
              >Deny</Button
            >
          </span>
        </li>
      {/each}
    </ul>
  {/if}

  {#if hostRefusals.length > 0}
    <h3>Refused while running</h3>
    <Alert appearance="inline" variant="warn">
      A page it reads can make it ask for a host, and this job's file did not name these. Add one
      only if you expect it to use that host.
    </Alert>
    <ul class="divided-list">
      {#each hostRefusals as row (row.entry)}
        <li class="entry-row">
          <span class="entry-name mono">{row.entry}</span>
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
      {#each subject.hosts as entry (entry)}
        <li class="entry-row">
          <span class="entry-name mono">{entry}</span>
          <Button
            size="sm"
            variant="secondary"
            disabled={busy}
            ariaLabel="Remove {entry}"
            onclick={() => run(() => removeNetworkGrant(subject.subject, entry))}>Remove</Button
          >
        </li>
      {/each}
      {#each subject.skills as name (name)}
        <li class="entry-row">
          <span class="entry-name mono">{name}</span>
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

<ConfirmDialog
  bind:open={grantSkill.open}
  title="Grant {grantSkill.target ?? 'this skill'}"
  message="This grant is unbounded. With {grantSkill.target ??
    'this skill'}, it can send what it holds to any host a page or a command names, and no host list applies."
  confirmLabel="Grant"
  busyLabel="Granting…"
  confirmVariant="danger"
  onConfirm={confirmSkill}
/>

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
      {@render jobText()}
    </div>
  {/snippet}
</ConfirmDialog>

<ConfirmDialog
  bind:open={approveAll.open}
  title="Approve everything this job declared"
  confirmLabel="Approve all"
  busyLabel="Saving…"
  confirmVariant={declaredAccess || declaredUnbounded.length > 0 ? 'danger' : 'primary'}
  onConfirm={confirmApproveAll}
>
  {#snippet body()}
    <div class="vstack">
      <p>This job may then use each of these:</p>
      <ul class="approve-list">
        {#each declared as row (row.entry)}
          <li class:mono={!ACCESS_REQUESTS.has(row.entry)}>{entryLabel(row.entry)}</li>
        {/each}
      </ul>
      {#if declaredUnbounded.length > 0}
        <p>
          With {declaredUnbounded.join(' and ')}, it can send what it holds to any host a page or a
          command names, and no host list applies.
        </p>
      {/if}
      {#if declaredAccess?.entry === 'public'}
        <p>
          With public access it runs with open web and nothing private: no memory, no files, no
          credentials and no room notes.
        </p>
      {:else if declaredAccess}
        <p>
          Full access is unbounded. This text runs with your browser profile and every skill, and
          can send what it reads to any public host.
        </p>
      {/if}
      {#if declaredAccess}
        <p>You are approving this exact text. Editing it drops the approval.</p>
        {@render jobText()}
      {/if}
    </div>
  {/snippet}
</ConfirmDialog>

<ConfirmDialog
  bind:open={approve.open}
  title={approve.target === 'public' ? 'Give this job public access' : 'Give this job full access'}
  confirmLabel={needsApproval ? 'Approve' : 'Change access'}
  busyLabel="Saving…"
  confirmVariant="danger"
  onConfirm={confirmAccess}
>
  {#snippet body()}
    <div class="vstack">
      {#if approve.target === 'public'}
        <p>
          This text runs with open web and nothing private: no memory, no files, no credentials and
          no room notes. A job that relies on any of those will stop working.
        </p>
      {:else}
        <p>
          Full access is unbounded. This text runs with your browser profile and every skill, and
          can send what it reads to any public host.
        </p>
      {/if}
      {#if needsApproval}
        <p>You are approving this exact text. Editing it drops the approval.</p>
      {:else}
        <p>Your operator lets this run without approval, so its text is not reviewed.</p>
      {/if}
      {@render jobText()}
    </div>
  {/snippet}
</ConfirmDialog>

<style>
  .section-head {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: var(--space-2);
  }

  .approve-list {
    margin: 0;
    overflow-wrap: anywhere;
  }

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

  .entry-name {
    min-width: 0;
    overflow-wrap: anywhere;
  }

  .job-text {
    margin: 0;
    max-height: 16rem;
    overflow: auto;
    white-space: pre-wrap;
    overflow-wrap: anywhere;
    font-size: var(--text-sm);
  }
</style>
