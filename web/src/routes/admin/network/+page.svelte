<script lang="ts">
  import { onMount } from 'svelte';
  import {
    AuthError,
    GroupApiError,
    decideNetworkRequest,
    getAdminNetwork,
    revokeNetworkSite,
    type AdminNetwork,
    type AdminNetworkDecision,
    type AdminNetworkGrant,
    type AdminNetworkPending,
    type AdminNetworkRequest,
    type NetworkPerson,
  } from '$lib/api';
  import { getCurrentUser } from '$lib/userContext';
  import {
    Alert,
    Badge,
    Button,
    Card,
    CardGrid,
    ConfirmDialog,
    DataTable,
    Disclosure,
    EmptyState,
    Field,
    Input,
    KebabMenu,
    LoadState,
    Timestamp,
    type BadgeVariant,
    type DataTableColumn,
  } from '@minot/ui';
  import { notifyError, notifySuccess } from '@minot/ui/stores/notices';
  import { createConfirm } from '@minot/ui/ui/confirm.svelte';
  import { failureMessage } from '@minot/ui/ui/failure';
  import { latest } from '@minot/ui/ui/latest';
  import { onDocumentVisible } from '@minot/ui/ui/visibility';
  import Traffic from './Traffic.svelte';

  type Verdict = 'approve' | 'deny';

  /** What the server keeps of a note. */
  const NOTE_MAX = 300;

  const STATUS: Record<AdminNetworkDecision['status'], { label: string; variant: BadgeVariant }> = {
    approved: { label: 'Approved', variant: 'success' },
    denied: { label: 'Denied', variant: 'danger' },
    revoked: { label: 'Revoked', variant: 'neutral' },
  };

  const identity = getCurrentUser();

  let view = $state<AdminNetwork | null>(null);
  let loading = $state(true);
  let loadError = $state('');
  let notes = $state<Record<number, string>>({});
  let deciding = $state<{ id: number; verdict: Verdict } | null>(null);
  const revoking = createConfirm<AdminNetworkGrant>();

  const nothing = $derived(
    !!view && !view.pending.length && !view.approved.length && !view.decided.length,
  );

  const loads = latest();

  async function load() {
    const current = loads.next();
    loading = true;
    loadError = '';
    try {
      const next = await getAdminNetwork();
      if (current()) view = next;
    } catch (e) {
      if (!current()) return;
      if (e instanceof AuthError) identity.expireSession();
      else loadError = 'Could not load the network access requests.';
    } finally {
      if (current()) loading = false;
    }
  }

  onMount(() => {
    void load();
    // Requests and other admins' decisions arrive behind the page.
    const stop = onDocumentVisible(() => void load());
    return () => {
      stop();
      loads.dispose();
    };
  });

  /** Reports a refused write. Where the list is out of date it is read again. */
  async function failed(e: unknown) {
    if (e instanceof AuthError) {
      identity.expireSession();
      return;
    }
    notifyError(failureMessage(e));
    if (e instanceof GroupApiError && (e.status === 409 || e.status === 404)) await load();
  }

  async function decide(request: AdminNetworkPending, verdict: Verdict) {
    if (deciding) return;
    deciding = { id: request.id, verdict };
    try {
      await decideNetworkRequest(request.id, verdict, (notes[request.id] ?? '').trim());
      notifySuccess(
        `${request.host} ${verdict === 'approve' ? 'approved' : 'denied'} for ${request.user.display_name}.`,
      );
      await load();
    } catch (e) {
      await failed(e);
    } finally {
      deciding = null;
    }
  }

  async function revoke(grant: AdminNetworkGrant) {
    try {
      await revokeNetworkSite(grant.user.user_id, grant.host);
      await load();
    } catch (e) {
      await failed(e);
    }
  }

  function reasonLabel(request: AdminNetworkRequest): string {
    return request.reason && request.created_via === 'chat'
      ? `Reason, written by ${identity.user.bot_name}`
      : 'Reason';
  }

  /** A revoked row still holds the note of its approval, which is not about the removal. */
  function noteOf(decision: AdminNetworkDecision): string {
    return decision.status === 'revoked' ? '' : decision.note;
  }

  const nameOf = (person: NetworkPerson | null) => person?.display_name ?? null;

  const grantColumns: DataTableColumn<AdminNetworkGrant>[] = [
    { key: 'site', label: 'Site', value: (g) => g.host, grow: true, primary: true },
    {
      key: 'user',
      label: 'User',
      value: (g) => g.user.display_name,
      width: '9rem',
      cardHidden: true,
    },
    {
      key: 'by',
      label: 'Approved by',
      value: (g) => nameOf(g.approved_by),
      width: '9rem',
      cardHidden: true,
    },
    { key: 'at', label: 'Date', value: (g) => g.approved_at, width: '8rem', cardHidden: true },
    {
      key: 'actions',
      label: '',
      value: () => null,
      width: 'var(--table-actions-width)',
      class: 'col-actions',
    },
  ];

  const decisionColumns: DataTableColumn<AdminNetworkDecision>[] = [
    { key: 'site', label: 'Site', value: (d) => d.host, grow: true, primary: true },
    {
      key: 'user',
      label: 'User',
      value: (d) => d.user.display_name,
      width: '8rem',
      cardHidden: true,
    },
    {
      key: 'status',
      label: 'Decision',
      value: (d) => STATUS[d.status].label,
      width: '7rem',
      cardHidden: true,
    },
    {
      key: 'by',
      label: 'By',
      value: (d) => nameOf(d.decided_by),
      width: '8rem',
      cardHidden: true,
    },
    { key: 'at', label: 'Date', value: (d) => d.decided_at, width: '8rem', cardHidden: true },
  ];
</script>

{#snippet grantCell(grant: AdminNetworkGrant, col: DataTableColumn<AdminNetworkGrant>)}
  {#if col.key === 'site'}
    <span class="title-card">{grant.host}</span>
    <p class="caption card-only">
      {grant.user.display_name}{#if grant.approved_by}, approved by {grant.approved_by.display_name}
        on <Timestamp value={grant.approved_at} />{/if}
    </p>
  {:else if col.key === 'at'}
    <Timestamp value={grant.approved_at} empty="—" />
  {:else if col.key === 'actions'}
    <KebabMenu
      items={[{ label: 'Revoke', danger: true, onSelect: () => revoking.ask(grant) }]}
      ariaLabel="Actions for {grant.host}, {grant.user.display_name}"
    />
  {:else}
    {col.value(grant) ?? '—'}
  {/if}
{/snippet}

{#snippet statusBadge(decision: AdminNetworkDecision)}
  <Badge size="sm" variant={STATUS[decision.status].variant}>{STATUS[decision.status].label}</Badge>
{/snippet}

{#snippet decisionCell(decision: AdminNetworkDecision, col: DataTableColumn<AdminNetworkDecision>)}
  {#if col.key === 'site'}
    <span class="site">
      <span class="title-card">{decision.host}</span>
      <span class="card-only">{@render statusBadge(decision)}</span>
    </span>
    <div class="caption card-only">
      {decision.user.display_name}{#if decision.decided_by}, by
        {decision.decided_by.display_name}{/if} on <Timestamp value={decision.decided_at} />
    </div>
  {:else if col.key === 'status'}
    {@render statusBadge(decision)}
  {:else if col.key === 'at'}
    <Timestamp value={decision.decided_at} />
  {:else}
    {col.value(decision) ?? '—'}
  {/if}
{/snippet}

{#snippet asked(request: AdminNetworkRequest, format?: 'relative')}
  <dt>Asked</dt>
  <dd>
    <Timestamp value={request.created_at} {format} />
    {request.created_via === 'chat' ? 'in a chat' : 'in Settings'}
  </dd>
{/snippet}

{#snippet reason(request: AdminNetworkRequest)}
  <dt>{reasonLabel(request)}</dt>
  <dd class:muted={!request.reason}>{request.reason || 'None given'}</dd>
{/snippet}

{#snippet decisionDetail(decision: AdminNetworkDecision)}
  <dl class="kv-stacked">
    <div class="wide">{@render asked(decision)}</div>
    <div class="wide">{@render reason(decision)}</div>
    {#if noteOf(decision)}
      <div class="wide">
        <dt>Note</dt>
        <dd>{noteOf(decision)}</dd>
      </div>
    {/if}
  </dl>
{/snippet}

{#snippet requestCard(request: AdminNetworkPending)}
  {@const name = request.user.display_name}
  {@const mine = deciding?.id === request.id ? deciding.verdict : null}
  <Card data-fill>
    {#snippet heading()}<span class="host">{request.host}</span>{/snippet}
    {#snippet status()}<Badge size="sm" variant="warn">Waiting</Badge>{/snippet}
    <dl class="kv-stacked">
      <div>
        <dt>User</dt>
        <dd>{name}</dd>
      </div>
      <div>{@render asked(request, 'relative')}</div>
      <div>
        <dt>Stored credential</dt>
        <dd>{request.has_credential ? 'Yes, for this site' : 'None'}</dd>
      </div>
      <div class="wide">{@render reason(request)}</div>
      {#if request.earlier_denials.length}
        <div class="wide">
          <dt>Denied before</dt>
          <dd>
            <ul class="list-reset denials">
              {#each request.earlier_denials as denial, i (i)}
                <li>
                  <Timestamp value={denial.decided_at} />{#if denial.decided_by}, by
                    {denial.decided_by.display_name}{/if}
                  {#if denial.note}<p class="muted">{denial.note}</p>{/if}
                </li>
              {/each}
            </ul>
          </dd>
        </div>
      {/if}
    </dl>
    <div class="vstack decision">
      <Field label="Note" optional wide description="{name} sees it with your answer.">
        <Input
          bind:value={() => notes[request.id] ?? '', (text) => (notes[request.id] = text)}
          maxlength={NOTE_MAX}
          disabled={!!mine}
        />
      </Field>
      <div class="hstack">
        <Button
          variant="primary"
          size="sm"
          loading={mine === 'approve'}
          loadingLabel="Approving…"
          disabled={!!deciding}
          ariaLabel="Approve {request.host} for {name}"
          onclick={() => decide(request, 'approve')}>Approve</Button
        >
        <Button
          variant="secondary"
          size="sm"
          loading={mine === 'deny'}
          loadingLabel="Denying…"
          disabled={!!deciding}
          ariaLabel="Deny {request.host} for {name}"
          onclick={() => decide(request, 'deny')}>Deny</Button
        >
      </div>
      <p class="caption">
        Applies to {name}'s own chats, from the next message. Their programs can then send anything
        to this site.
      </p>
    </div>
  </Card>
{/snippet}

<div class="settings admin-page card-pane">
  <div class="requests">
    <LoadState
      {loading}
      error={loadError}
      hasData={!!view}
      empty={nothing}
      loadingLabel="Loading network access…"
      onRetry={load}
    >
      {#snippet header()}
        {#if view && !view.programs_limited}
          <Alert title="Programs are not limited on this install">
            The sandbox or its network proxy is not in use. A decision here changes nothing, and
            what programs and skill commands send is not recorded.
          </Alert>
        {/if}
      {/snippet}
      {#snippet emptyState()}
        <EmptyState title="No requests">
          When a user asks for a site that programs in their chats cannot reach, the request waits
          here.
        </EmptyState>
      {/snippet}

      {#if view}
        {#if view.pending.length}
          <CardGrid columns={2}>
            {#each view.pending as request (request.id)}
              {@render requestCard(request)}
            {/each}
          </CardGrid>
        {:else}
          <Card title="Waiting">
            <EmptyState size="sm">No requests are waiting.</EmptyState>
          </Card>
        {/if}

        <Card title="Approved">
          {#if view.approved.length}
            <DataTable
              columns={grantColumns}
              rows={view.approved}
              cell={grantCell}
              rowKey={(g) => `${g.user.user_id} ${g.host}`}
              label="Approved sites"
              bleed
              cards
            />
          {:else}
            <EmptyState size="sm">No sites are approved.</EmptyState>
          {/if}
        </Card>

        {#if view.decided.length}
          <Disclosure variant="card" summary="Recent decisions">
            <DataTable
              columns={decisionColumns}
              rows={view.decided}
              cell={decisionCell}
              detail={decisionDetail}
              rowKey={(d) => d.id}
              rowLabel={(d) => `${d.host}, ${d.user.display_name}`}
              label="Recent decisions"
              bleed
              cards
            />
          </Disclosure>
        {/if}
      {/if}
    </LoadState>
  </div>

  <Traffic />
</div>

<ConfirmDialog
  bind:open={revoking.open}
  title="Revoke access"
  message={revoking.target
    ? `Are you sure you want to revoke ${revoking.target.host} for ${revoking.target.user.display_name}? ` +
      'Programs in their chats cannot reach it from the next message on.'
    : ''}
  confirmLabel="Revoke"
  busyLabel="Revoking…"
  onConfirm={() => revoking.target && revoke(revoking.target)}
/>

<style>
  /* Apart from the traffic below, so that a failed load of either leaves the other. */
  .requests {
    display: flex;
    flex-direction: column;
    gap: var(--space-4);
  }
  .host {
    overflow-wrap: anywhere;
  }
  .wide {
    grid-column: 1 / -1;
  }
  .denials {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
  }
  /* Cards beside each other have reasons of different lengths; the answers line up. */
  .decision {
    margin-top: auto;
  }
  .site {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--space-1) var(--space-2);
  }
</style>
