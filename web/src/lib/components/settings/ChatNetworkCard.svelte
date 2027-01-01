<script lang="ts">
  import { onMount } from 'svelte';
  import { base } from '$app/paths';
  import {
    AuthError,
    askForChatSite,
    getChatNetwork,
    removeChatSite,
    withdrawChatSite,
    type ChatNetwork,
  } from '$lib/api';
  import { getCurrentUser } from '$lib/userContext';
  import {
    Badge,
    Button,
    Card,
    ConfirmDialog,
    DataTable,
    EmptyState,
    Field,
    FormModal,
    FormStack,
    Input,
    KebabMenu,
    LoadState,
    Timestamp,
    type BadgeVariant,
    type DataTableColumn,
    type KebabItem,
  } from '@minot/ui';
  import { notify, notifyError } from '@minot/ui/stores/notices';
  import { createConfirm } from '@minot/ui/ui/confirm.svelte';
  import { failureMessage } from '@minot/ui/ui/failure';
  import { latest } from '@minot/ui/ui/latest';
  import { onDocumentVisible } from '@minot/ui/ui/visibility';

  /** What the server keeps of a reason. */
  const REASON_MAX = 300;

  type SiteState = 'waiting' | 'approved' | 'blocked' | 'denied';
  interface Site {
    state: SiteState;
    host: string;
    /** Null for an approval with no request behind it. */
    at: string | null;
    /** The line under the name. */
    text: string;
    menu: KebabItem[];
  }

  const STATUS: Record<SiteState, { label: string; variant: BadgeVariant }> = {
    waiting: { label: 'Waiting', variant: 'warn' },
    approved: { label: 'Approved', variant: 'success' },
    blocked: { label: 'Blocked', variant: 'danger' },
    denied: { label: 'Denied', variant: 'danger' },
  };

  const identity = getCurrentUser();

  let view = $state<ChatNetwork | null>(null);
  let loading = $state(true);
  let error = $state('');
  let asking = $state(false);
  let host = $state('');
  let reason = $state('');
  let hostError = $state('');
  let withdrawing = $state(false);
  const removing = createConfirm<string>();

  const sites = $derived(view ? sitesOf(view) : []);

  /** One row for each site. A denial is left out once the site was asked for again. */
  function sitesOf({ pending, approved, denied }: ChatNetwork): Site[] {
    const rows: Site[] = [
      ...pending.map((request) => ({
        state: 'waiting' as const,
        host: request.host,
        at: request.created_at,
        text: request.reason && `Reason: ${request.reason}`,
        menu: [
          {
            label: 'Withdraw',
            disabled: withdrawing,
            onSelect: () => void withdraw(request.id),
          },
        ],
      })),
      ...approved.map((grant) => ({
        state: grant.blocked ? ('blocked' as const) : ('approved' as const),
        host: grant.host,
        at: grant.approved_at,
        text: grant.blocked ? 'An administrator blocked this site.' : '',
        menu: [{ label: 'Remove', danger: true, onSelect: () => removing.ask(grant.host) }],
      })),
    ];
    // The newest denial comes first.
    for (const denial of denied) {
      if (rows.some((row) => row.host === denial.host)) continue;
      rows.push({
        state: 'denied',
        host: denial.host,
        at: denial.decided_at,
        text: denial.note && `Note: ${denial.note}`,
        menu: [],
      });
    }
    return rows;
  }

  const loads = latest();

  async function load() {
    const current = loads.next();
    loading = true;
    error = '';
    try {
      const next = await getChatNetwork();
      if (current()) view = next;
    } catch (e) {
      if (!current()) return;
      if (e instanceof AuthError) identity.expireSession();
      else error = 'Could not load the sites for your chats.';
    } finally {
      if (current()) loading = false;
    }
  }

  onMount(() => {
    void load();
    // An admin decides, and a chat asks, behind the page.
    const stop = onDocumentVisible(() => void load());
    return () => {
      stop();
      loads.dispose();
    };
  });

  /** Reports a refused change. Where the list is out of date it is read again. */
  async function failed(e: unknown) {
    if (e instanceof AuthError) {
      identity.expireSession();
      return;
    }
    notifyError(failureMessage(e));
    const status = (e as { status?: number }).status;
    if (status === 409 || status === 404) await load();
  }

  function openAsk() {
    host = '';
    reason = '';
    hostError = '';
    asking = true;
  }

  async function ask() {
    hostError = '';
    const site = host.trim();
    try {
      const { status } = await askForChatSite(site, reason.trim());
      if (status === 'already_requested') notify(`${site} is already waiting for an answer.`);
    } catch (e) {
      if (e instanceof AuthError) {
        identity.expireSession();
        return false;
      }
      if ((e as { field?: string | null }).field !== 'host') throw e;
      hostError = failureMessage(e);
      return false;
    }
    void load();
  }

  async function withdraw(id: number) {
    if (withdrawing) return;
    withdrawing = true;
    try {
      await withdrawChatSite(id);
      await load();
    } catch (e) {
      await failed(e);
    } finally {
      withdrawing = false;
    }
  }

  async function remove(site: string) {
    try {
      await removeChatSite(site);
      await load();
    } catch (e) {
      await failed(e);
    }
  }

  const columns: DataTableColumn<Site>[] = [
    { key: 'site', label: 'Site', value: (s) => s.host, grow: true, primary: true },
    {
      key: 'status',
      label: 'Status',
      value: (s) => STATUS[s.state].label,
      width: '7rem',
      cardHidden: true,
    },
    { key: 'at', label: 'Date', value: (s) => s.at, width: '8rem', cardHidden: true },
    {
      key: 'actions',
      label: '',
      value: () => null,
      width: 'var(--table-actions-width)',
      class: 'col-actions',
    },
  ];
</script>

{#snippet statusBadge(site: Site)}
  <Badge size="sm" variant={STATUS[site.state].variant}>{STATUS[site.state].label}</Badge>
{/snippet}

{#snippet cell(site: Site, col: DataTableColumn<Site>)}
  {#if col.key === 'site'}
    <span class="title-card">{site.host}</span>
    <div class="card-only state">
      <span class="hstack caption">
        {@render statusBadge(site)}
        <Timestamp value={site.at} empty="" />
      </span>
    </div>
    {#if site.text}<p class="caption">{site.text}</p>{/if}
  {:else if col.key === 'status'}
    {@render statusBadge(site)}
  {:else if col.key === 'at'}
    <Timestamp value={site.at} empty="—" />
  {:else if site.menu.length}
    <KebabMenu items={site.menu} ariaLabel="Actions for {site.host}" />
  {/if}
{/snippet}

<Card
  title="Network access for chats"
  description="Sites that programs in your chats may reach, from your next message."
>
  {#snippet actions()}
    {#if view}
      <Button variant="pill" size="sm" onclick={openAsk}>Ask for a site</Button>
    {/if}
  {/snippet}
  <LoadState scope="card" {loading} {error} hasData={!!view} onRetry={load}>
    {#if sites.length}
      <DataTable
        {columns}
        rows={sites}
        {cell}
        rowKey={(site) => `${site.state} ${site.host}`}
        label="Sites for your chats"
        bleed
        cards
      />
    {:else}
      <EmptyState size="sm">No sites yet. Ask when a program in a chat cannot reach one.</EmptyState
      >
    {/if}
    <p class="caption">
      Reading web pages and using the browser need no approval.
      <a href="{base}/settings/jobs">Scheduled jobs</a>
      {#if identity.user.features?.assignments}
        and <a href="{base}/settings/assignments">assignments</a> are approved on their own pages.
      {:else}
        are approved on their own page.
      {/if}
    </p>
  </LoadState>
</Card>

<FormModal
  bind:open={asking}
  title="Ask for a site"
  description="An administrator decides, and you get a notification."
  submitLabel="Send request"
  busyLabel="Sending…"
  canSubmit={host.trim() !== ''}
  onSubmit={ask}
  onCancel={() => (asking = false)}
>
  <FormStack>
    <Field label="Site" error={hostError} description="The exact name, with no https:// in front.">
      <Input
        bind:value={host}
        invalid={!!hostError}
        monospace
        autocomplete="off"
        autocapitalize="none"
        spellcheck={false}
        placeholder="api.example.com"
      />
    </Field>
    <Field label="Reason" optional description="The administrator reads it.">
      <Input bind:value={reason} autocomplete="off" maxlength={REASON_MAX} />
    </Field>
  </FormStack>
</FormModal>

<ConfirmDialog
  bind:open={removing.open}
  title="Remove site"
  message="Are you sure you want to remove {removing.target}? Programs in your chats cannot reach it from your next message on, and an administrator has to approve it again."
  confirmLabel="Remove"
  busyLabel="Removing…"
  onConfirm={() => (removing.target ? remove(removing.target) : undefined)}
/>

<style>
  .state {
    margin-block: var(--space-1);
  }
</style>
