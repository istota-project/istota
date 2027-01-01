<script lang="ts">
  import { onMount } from 'svelte';
  import { base } from '$app/paths';
  import {
    AuthError,
    getAdminUsers,
    createAdminUser,
    adminUserAction,
    type AdminUsers,
    type AdminUser,
    type AdminUserAction,
    GroupApiError,
    type StepUpProof,
  } from '$lib/api';
  import {
    Alert,
    Button,
    Input,
    Field,
    Badge,
    ConfirmDialog,
    EmptyState,
    FormModal,
    FormStack,
    KebabMenu,
    Disclosure,
    type KebabItem,
    LoadState,
    Card,
    DataTable,
    type DataTableColumn,
    Timestamp,
  } from '@minot/ui';
  import { StepUpDialog, isStepUpRefusal } from '$lib/components/settings';
  import UserCell from '$lib/admin/UserCell.svelte';
  import { signInStateLabel } from '$lib/admin/signInState';
  import { failureMessage } from '@minot/ui/ui/failure';
  import { createConfirm } from '@minot/ui/ui/confirm.svelte';
  import { notifyError } from '@minot/ui/stores/notices';
  import AdminUserModal from './AdminUserModal.svelte';

  let view = $state<AdminUsers | null>(null);
  let error = $state('');
  let notice = $state('');
  let busy = $state(false);
  let userId = $state('');
  let email = $state('');
  let displayName = $state('');
  /* The user whose settings editor is open, or null. */
  let editing = $state<string | null>(null);
  let formOpen = $state(false);
  let confirmingCreate = $state(false);
  let formError = $state('');
  const confirmation = createConfirm<{ user: AdminUser; action: AdminUserAction }>();
  const pending = $derived(confirmation.target);
  const disableCopy =
    'Disable blocks email and Nextcloud sign-in and ends existing web sessions. It does not stop scheduled work.';
  const removeCopy =
    'Remove withdraws email login and ends existing web sessions. A fresh Nextcloud sign-in is still allowed when Nextcloud is enabled. The profile and user data are kept.';

  // With the table on screen a failure is an action failing, so it is a
  // notice; before the first load it is the pane's load failure.
  function failed(e: unknown) {
    if (e instanceof AuthError) {
      window.location.assign(`${base}/login`);
      return;
    }
    const message = e instanceof Error ? e.message : 'The user operation failed.';
    if (view) notifyError(message);
    else error = message;
  }

  async function load() {
    try {
      view = await getAdminUsers();
    } catch (e) {
      failed(e);
    }
  }
  onMount(load);

  async function submit() {
    if (!/^[a-z0-9][a-z0-9._-]{0,31}$/.test(userId)) {
      throw new Error(
        'Use 1–32 lowercase letters, digits, dots, underscores or hyphens, starting with a letter or digit.',
      );
    }
    formError = '';
    try {
      await create();
    } catch (e) {
      // An ID that already carries access is confirmed first. `unavailable`
      // means this admin has no way to confirm, which the form says.
      if (!isStepUpRefusal(e) || (e as GroupApiError).reason === 'unavailable') throw e;
      confirmingCreate = true;
      return false;
    }
  }

  async function createConfirmed(proof: StepUpProof) {
    try {
      await create(proof);
    } catch (e) {
      if (isStepUpRefusal(e)) throw e;
      formError = failureMessage(e);
    }
  }

  async function create(proof?: StepUpProof) {
    const submitted = userId;
    busy = true;
    try {
      await createAdminUser({ user_id: userId, email, display_name: displayName }, proof);
      notice = 'Identity saved and invitation sent.';
      const created = userId;
      userId = email = displayName = '';
      formOpen = false;
      // The editor holds everything the create form does not ask for.
      editing = created;
      await load();
    } catch (e) {
      if (e instanceof AuthError) return failed(e);
      await load();
      // The user is saved before the invitation is sent, so sending the form
      // again would only be told they exist. Their row sends another.
      const saved = view?.users.some((user) => user.user_id === submitted);
      if (!(e instanceof GroupApiError) || e.status < 500 || !saved) throw e;
      formOpen = false;
      notifyError(e.message);
    } finally {
      busy = false;
    }
  }

  function edit(user: AdminUser) {
    notice = '';
    editing = user.user_id;
  }

  function add() {
    userId = email = displayName = '';
    notice = formError = '';
    formOpen = true;
  }

  const stateOf = (user: AdminUser) => signInStateLabel(user.identity, user.state);

  // User and Email are the unsized columns, so they share what the others leave.
  const columns: DataTableColumn<AdminUser>[] = [
    { key: 'user', label: 'User', value: (u) => u.display_name || u.user_id, primary: true },
    {
      key: 'email',
      label: 'Email',
      value: (u) => u.identity?.email,
      class: 'col-email cell-truncate',
    },
    { key: 'access', label: 'Sign-in', value: stateOf, width: '8.5rem', class: 'col-access' },
    {
      key: 'login',
      label: 'Last login',
      value: (u) => u.identity?.last_login_at,
      width: '7rem',
      class: 'col-last-login',
    },
    {
      key: 'actions',
      label: '',
      value: () => null,
      width: 'var(--table-actions-width)',
      class: 'col-actions',
    },
  ];

  function userActions(user: AdminUser): KebabItem[] {
    const editItem: KebabItem = { label: 'Edit settings', onSelect: () => edit(user) };
    const signOutItem: KebabItem = {
      label: 'Sign out everywhere',
      disabled: busy,
      onSelect: () => requestConfirmation(user, 'logout-all'),
    };
    // A login email is attached from the editor's Login section.
    if (!user.identity) return [editItem, signOutItem];
    const mailDisabled = busy || !view?.email_enabled || user.identity?.disabled;
    return [
      editItem,
      { label: 'Send invitation', disabled: mailDisabled, onSelect: () => act(user, 'invite') },
      { label: 'Send password reset', disabled: mailDisabled, onSelect: () => act(user, 'reset') },
      signOutItem,
      {
        label: user.identity?.disabled ? 'Enable web access' : 'Disable web access',
        disabled: busy,
        onSelect: () =>
          user.identity?.disabled ? act(user, 'enable') : requestConfirmation(user, 'disable'),
      },
      {
        label: 'Remove email login',
        danger: true,
        disabled: busy,
        onSelect: () => requestConfirmation(user, 'remove'),
      },
    ];
  }

  async function act(user: AdminUser, action: AdminUserAction) {
    if (busy) return;
    busy = true;
    notice = '';
    try {
      await adminUserAction(user.user_id, action);
      notice = ['invite', 'reset'].includes(action) ? 'Link sent.' : 'Identity updated.';
    } catch (e) {
      failed(e);
    } finally {
      await load();
      busy = false;
    }
  }

  function requestConfirmation(user: AdminUser, action: AdminUserAction) {
    confirmation.ask({ user, action });
  }

  const confirmationTitle = $derived(
    pending?.action === 'remove'
      ? 'Remove email login'
      : pending?.action === 'logout-all'
        ? 'Sign out everywhere'
        : 'Disable web access',
  );
  const confirmationCopy = $derived(
    pending?.action === 'remove'
      ? removeCopy
      : pending?.action === 'logout-all'
        ? 'End all email and Nextcloud web sessions. Nextcloud service credentials are kept.'
        : disableCopy,
  );
</script>

{#snippet cell(user: AdminUser, col: DataTableColumn<AdminUser>)}
  {#if col.key === 'user'}
    <UserCell userId={user.user_id} displayName={user.display_name} isAdmin={user.is_admin}>
      {#snippet badges()}
        {#if user.delegated?.problem}
          <Badge size="sm" variant="warn" title="Answers to {user.delegated.problem}"
            >Unattended</Badge
          >
        {:else if user.delegated}
          <Badge size="sm" variant="info" title="Answers to {user.delegated.label}">Delegated</Badge
          >
        {/if}
      {/snippet}
    </UserCell>
    <p class="caption sign-in">
      {#if user.identity}{user.identity.email} ·{/if}
      {stateOf(user)}
    </p>
  {:else if col.key === 'email'}
    <span title={user.identity?.email}>{user.identity?.email ?? '—'}</span>
  {:else if col.key === 'access'}
    <Badge size="sm" variant={user.identity?.disabled ? 'partial' : 'neutral'}
      >{stateOf(user)}</Badge
    >
  {:else if col.key === 'login'}
    {#if user.identity}<Timestamp
        value={user.identity.last_login_at}
        format="relative"
        empty="Never"
      />{:else}—{/if}
  {:else if col.key === 'actions'}
    <KebabMenu
      items={userActions(user)}
      ariaLabel="Actions for {user.display_name || user.user_id}"
    />
  {/if}
{/snippet}

<div class="settings admin-page card-pane">
  <LoadState loading={!view && !error} error={view ? null : error} loadingLabel="Loading users…">
    {#if view}
      {#if notice}<Alert appearance="inline" variant="success" role="status">{notice}</Alert>{/if}
      {#if !view.email_enabled}
        <Alert appearance="inline" variant="warn">
          Email sign-in is not enabled. Sending links and attaching email are unavailable.
        </Alert>
      {/if}
      <Disclosure variant="card" summary="About web access">
        <p>{disableCopy}</p>
        <p>{removeCopy}</p>
        <p>
          Sign out everywhere ends email and Nextcloud web sessions. These controls do not revoke
          Nextcloud service credentials.
        </p>
      </Disclosure>
      <Card title="Users">
        {#snippet actions()}
          <Button variant="primary" size="sm" onclick={add} disabled={busy || !view?.email_enabled}
            >Add user</Button
          >
        {/snippet}
        {#if view.users.length === 0}
          <EmptyState>No users yet. Add a user to send their first invitation.</EmptyState>
        {:else}
          <!-- The row is a shortcut; the kebab's "Edit settings" is the
               keyboard route to the same editor. -->
          <DataTable
            {columns}
            rows={view.users}
            {cell}
            rowKey={(u) => u.user_id}
            label="Users"
            onrowclick={edit}
            class="users-table"
            bleed
            onCard
          />
        {/if}
      </Card>
      {#if view.orphans.length}
        <Card
          title="Identities without profiles"
          description="These accounts cannot sign in. Restore their profiles with the operator CLI or remove their email login."
        >
          {#each view.orphans as user (user.user_id)}
            <div class="orphan-row">
              <div>
                <div class="user-name">{user.user_id}</div>
                <div class="user-detail caption">{user.identity?.email}</div>
              </div>
              <Button
                variant="danger"
                size="sm"
                disabled={busy}
                onclick={() => requestConfirmation(user, 'remove')}>Remove email login</Button
              >
            </div>
          {/each}
        </Card>
      {/if}
    {/if}
  </LoadState>
</div>

<FormModal
  bind:open={formOpen}
  title="Add user"
  description="Send an invitation to set up web access."
  submitLabel="Add and invite"
  busyLabel="Sending…"
  {busy}
  error={formError}
  canSubmit={!!view?.email_enabled && !!userId.trim() && !!email.trim()}
  onSubmit={submit}
  onCancel={() => (formOpen = false)}
>
  <FormStack gap={4} disabled={busy}>
    <Field
      label="User ID"
      warning="This becomes a directory name: 1–32 lowercase letters, digits, dots, underscores or hyphens; start with a letter or digit."
    >
      <Input aria-label="User ID" bind:value={userId} required />
    </Field>
    <Field label="Email"><Input type="email" bind:value={email} required /></Field>
    <Field label="Display name" optional><Input bind:value={displayName} /></Field>
    <p class="form-note description">
      New users can sign in immediately. Their background work starts after the next daemon reload.
    </p>
  </FormStack>
</FormModal>

{#if confirmingCreate}
  <StepUpDialog
    action="admin_identity_change"
    name={userId}
    onConfirm={createConfirmed}
    onComplete={() => (confirmingCreate = false)}
    onCancel={() => (confirmingCreate = false)}
  />
{/if}

{#if editing}
  <AdminUserModal
    userId={editing}
    onClose={() => (editing = null)}
    onChanged={load}
    onSignedOut={() => window.location.assign(`${base}/login`)}
  />
{/if}

<ConfirmDialog
  bind:open={confirmation.open}
  title={confirmationTitle}
  message={`${pending?.user.display_name || pending?.user.user_id || ''}: ${confirmationCopy}`}
  confirmLabel={pending?.action === 'remove'
    ? 'Remove'
    : pending?.action === 'logout-all'
      ? 'Sign out'
      : 'Disable'}
  busyLabel={pending?.action === 'remove'
    ? 'Removing…'
    : pending?.action === 'logout-all'
      ? 'Signing out…'
      : 'Disabling…'}
  onConfirm={() => pending && act(pending.user, pending.action)}
/>

<style>
  .form-note {
    margin: 0;
  }
  .user-name {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--space-2);
    overflow-wrap: anywhere;
  }
  .user-detail {
    margin-top: var(--space-1);
    overflow-wrap: anywhere;
  }
  .admin-page :global(.users-table tbody tr) {
    cursor: pointer;
  }
  .orphan-row {
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: center;
    gap: var(--space-3);
  }
  /* Stands in for the two columns that go on a phone, under the name and
     past its picture. */
  .sign-in {
    display: none;
    margin: var(--space-1) 0 0 calc(1.5rem + var(--space-2));
    overflow-wrap: anywhere;
  }
  /* Last login goes first (the user editor shows it), so the name and the
     email keep their room; then the email and the sign-in state move under
     the name. */
  @container settings (max-width: 46rem) {
    .admin-page :global(.col-last-login) {
      display: none;
    }
  }
  @container settings (max-width: 34rem) {
    .admin-page :global(:is(.col-email, .col-access)) {
      display: none;
    }
    .sign-in {
      display: block;
    }
  }
</style>
