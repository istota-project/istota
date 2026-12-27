<script lang="ts">
  import {
    Alert,
    Button,
    Field,
    Input,
    Select,
    Modal,
    ConfirmDialog,
    KebabMenu,
    Badge,
    Checkbox,
  } from '@minot/ui';
  import UserAvatar from '$lib/components/UserAvatar.svelte';
  import IndexRow from '$lib/components/workspace/IndexRow.svelte';
  import {
    getGroupUserOptions,
    getAdminGroupUserOptions,
    updateAdminGroup,
    putGroupMember,
    deleteGroupMember,
    updateGroup,
    GroupApiError,
    AuthError,
    type GroupDetail,
    type AdminGroupDetail,
    type GroupMember,
    type GroupDisclosure,
  } from '$lib/api';
  import { getCurrentUser } from '$lib/userContext';
  let {
    group,
    onChanged,
    administration = false,
  }: {
    group: GroupDetail | AdminGroupDetail;
    onChanged: (left?: boolean) => Promise<void>;
    administration?: boolean;
  } = $props();
  const current = getCurrentUser();
  const user = $derived(current.user);
  let busy = $state(false);
  let error = $state('');
  let memberOpen = $state(false);
  let metadataOpen = $state(false);
  let removeOpen = $state(false);
  let target = $state<GroupMember | null>(null);
  let userId = $state('');
  let role = $state<'member' | 'owner'>('member');
  let replacement = $state('');
  let acknowledged = $state(false);
  let users = $state<{ user_id: string; display_name: string }[]>([]);
  let disclosure = $state<GroupDisclosure | null>(null);
  let displayName = $state('');
  let kind = $state('');
  const replacements = $derived([
    { value: '', label: 'No replacement' },
    ...group.members
      .filter((m) => m.user_id !== userId && !m.disabled)
      .map((m) => ({ value: m.user_id, label: m.display_name })),
  ]);
  const options = $derived(
    users
      .filter((u) => !group.members.some((m) => m.user_id === u.user_id))
      .map((u) => ({ value: u.user_id, label: u.display_name })),
  );

  function report(e: unknown) {
    if (e instanceof AuthError) current.expireSession();
    error = e instanceof Error ? e.message : 'Could not save this change.';
    if (e instanceof GroupApiError && e.disclosure) disclosure = e.disclosure;
  }
  async function openMember(member: GroupMember | null, initialRole?: 'member' | 'owner') {
    target = member;
    userId = member?.user_id ?? '';
    role = initialRole ?? member?.role ?? 'member';
    replacement = '';
    acknowledged = false;
    disclosure = group.disclosure;
    error = '';
    memberOpen = true;
    if (!member) {
      busy = true;
      users = [];
      try {
        users = (
          await (administration ? getAdminGroupUserOptions() : getGroupUserOptions(group.group_id))
        ).users;
        userId = options[0]?.value ?? '';
      } catch (e) {
        report(e);
      } finally {
        busy = false;
      }
    }
  }
  async function saveMember() {
    if (busy || !userId || (!target && !acknowledged)) return;
    busy = true;
    error = '';
    try {
      const payload = {
        revision: group.revision,
        role,
        ...(!target ? { acknowledge_history: acknowledged } : {}),
        ...(replacement ? { replacement_owner: replacement } : {}),
      };
      if (administration) await updateAdminGroup(group.group_id, { ...payload, user_id: userId });
      else await putGroupMember(group.group_id, userId, payload);
      memberOpen = false;
      await onChanged();
    } catch (e) {
      report(e);
    } finally {
      busy = false;
    }
  }
  function openRemove(member: GroupMember) {
    target = member;
    userId = member.user_id;
    replacement = '';
    error = '';
    removeOpen = true;
  }
  // A refusal is reported in the dialog, which stays open (resolves false).
  async function removeMember(): Promise<boolean> {
    if (busy) return false;
    busy = true;
    error = '';
    try {
      const payload = {
        revision: group.revision,
        ...(replacement ? { replacement_owner: replacement } : {}),
      };
      if (administration)
        await updateAdminGroup(group.group_id, { ...payload, user_id: userId, role: null });
      else await deleteGroupMember(group.group_id, userId, payload);
      removeOpen = false;
      await onChanged(!administration && userId === user.username);
      return true;
    } catch (e) {
      report(e);
      return false;
    } finally {
      busy = false;
    }
  }
  function openMetadata() {
    displayName = group.display_name;
    kind = group.kind;
    error = '';
    metadataOpen = true;
  }
  async function saveMetadata() {
    if (busy) return;
    busy = true;
    error = '';
    try {
      await (administration ? updateAdminGroup : updateGroup)(group.group_id, {
        revision: group.revision,
        display_name: displayName,
        kind,
      });
      metadataOpen = false;
      await onChanged();
    } catch (e) {
      report(e);
    } finally {
      busy = false;
    }
  }
</script>

{#snippet reload()}<Button onclick={() => onChanged()}>Reload group details</Button>{/snippet}
{#snippet failure()}<Alert appearance="inline" variant="danger" role="alert" actions={reload}
    >{error}</Alert
  >{/snippet}

<div class="vstack">
  {#if group.system_key === 'all_users'}
    <p class="caption">Everyone in this installation; membership is automatic.</p>
  {/if}
  <div class="actions">
    {#if group.capabilities.manage && !group.system_key}
      <Button size="sm" onclick={() => openMember(null)}>Add member</Button>
      {#if administration && 'needs_owner' in group && group.needs_owner}
        <Button size="sm" variant="primary" onclick={() => openMember(null, 'owner')}
          >Assign owner</Button
        >
      {/if}
      <Button size="sm" onclick={openMetadata}>Edit group details</Button>
    {/if}
    {#if !administration && group.capabilities.leave && !group.system_key}
      <Button
        variant="danger"
        size="sm"
        onclick={() => {
          const self = group.members.find((m) => m.user_id === user.username);
          if (self) openRemove(self);
        }}>Leave group</Button
      >
    {/if}
  </div>
  <ul class="list-reset">
    {#each group.members as member (member.user_id)}
      {#snippet menu()}
        <KebabMenu
          ariaLabel={`Actions for ${member.display_name}`}
          items={[
            // The server refuses any role change for a disabled member; removal still works.
            ...(member.disabled
              ? []
              : [{ label: 'Change role', onSelect: () => openMember(member) }]),
            ...(administration && member.role !== 'owner' && !member.disabled
              ? [{ label: 'Make owner', onSelect: () => openMember(member, 'owner') }]
              : []),
            { label: 'Remove member', danger: true, onSelect: () => openRemove(member) },
          ]}
        />
      {/snippet}
      <IndexRow flush trailing={group.capabilities.manage && !group.system_key ? menu : undefined}>
        {#snippet leading()}
          <span class="member-face"
            ><UserAvatar
              kind="user"
              userId={member.user_id}
              label={member.display_name || member.user_id}
            /></span
          >
        {/snippet}
        {#snippet name()}
          <span class="index-name member-name truncate" title={member.user_id}
            >{member.display_name || member.user_id}</span
          >
        {/snippet}
        {#snippet badges()}
          <Badge variant={member.role === 'owner' ? 'info' : 'neutral'} size="sm"
            >{member.role === 'owner' ? 'Owner' : 'Member'}</Badge
          >
        {/snippet}
      </IndexRow>
    {/each}
  </ul>
  <p class="caption">
    Removal ends future access. Messages and downloads already received remain with their
    recipients.
  </p>
</div>

<Modal bind:open={memberOpen} title={target ? 'Change member role' : 'Add member'}>
  <div class="form-fields vstack">
    {#if target}<p>{target.display_name}</p>{:else}
      <Field label="User"
        ><Select bind:value={userId} {options} ariaLabel="User" fullWidth disabled={busy} /></Field
      >
      {#if !busy && !options.length}<p class="caption">
          Every available user is already a member.
        </p>{/if}
    {/if}
    <Field label="Role"
      ><Select
        bind:value={role}
        options={[
          { value: 'member', label: 'Member' },
          { value: 'owner', label: 'Owner' },
        ]}
        ariaLabel="Role"
        fullWidth
      /></Field
    >
    {#if target}
      <Field
        label="Replacement owner"
        warning="If this would leave other members without an owner, choose a replacement in the same change."
        ><Select
          bind:value={replacement}
          options={replacements}
          ariaLabel="Replacement owner"
          fullWidth
        /></Field
      >
    {:else if disclosure}
      <div class="disclosure">
        <p>This person will be able to read the existing shared material:</p>
        <ul>
          <li>{disclosure.memory}</li>
          {#if disclosure.files}<li>{disclosure.files}</li>{/if}
          {#each disclosure.rooms as room}<li>{room}</li>{/each}
          {#each disclosure.briefings as briefing}<li>{briefing}</li>{/each}
        </ul>
      </div>
      <Field label="I acknowledge access to this existing history" checkbox
        ><Checkbox bind:checked={acknowledged} /></Field
      >
    {/if}
    {#if error}{@render failure()}{/if}
  </div>
  {#snippet footer()}<Button
      variant="secondary"
      onclick={() => (memberOpen = false)}
      disabled={busy}>Cancel</Button
    ><Button
      variant="primary"
      onclick={saveMember}
      loading={busy}
      disabled={!userId || (!target && !acknowledged)}>{target ? 'Save role' : 'Add member'}</Button
    >{/snippet}
</Modal>
<Modal bind:open={metadataOpen} title="Edit group details">
  <div class="form-fields vstack">
    <Field label="Name"><Input bind:value={displayName} /></Field>
    <Field label="Kind" hint="A display label, such as family or team."
      ><Input bind:value={kind} /></Field
    >
    <p class="caption">Group ID: {group.group_id}</p>
    {#if error}{@render failure()}{/if}
  </div>
  {#snippet footer()}<Button
      variant="secondary"
      onclick={() => (metadataOpen = false)}
      disabled={busy}>Cancel</Button
    ><Button variant="primary" onclick={saveMetadata} loading={busy} disabled={!displayName.trim()}
      >Save details</Button
    >{/snippet}
</Modal>
<ConfirmDialog
  bind:open={removeOpen}
  title={!administration && userId === user.username ? 'Leave group' : 'Remove member'}
  confirmLabel={!administration && userId === user.username ? 'Leave' : 'Remove'}
  busyLabel={!administration && userId === user.username ? 'Leaving…' : 'Removing…'}
  onConfirm={removeMember}
>
  {#snippet body()}
    <p>
      Are you sure you want to {!administration && userId === user.username
        ? 'leave this group'
        : `remove ${target?.display_name}`}? Future access ends. Already delivered messages and
      downloads remain with recipients.
    </p>
    <Field
      label="Replacement owner"
      warning="Choose a replacement if this would leave other members without an owner."
      ><Select
        bind:value={replacement}
        options={replacements}
        ariaLabel="Replacement owner"
        fullWidth
      /></Field
    >
    {#if error}{@render failure()}{/if}
  {/snippet}
</ConfirmDialog>

<style>
  .actions {
    display: flex;
    flex-wrap: wrap;
    gap: var(--space-2);
  }
  .member-face {
    --avatar-size: 1.5rem;
    display: flex;
  }
  .member-name {
    font-weight: var(--weight-medium);
  }
  .form-fields p {
    margin: 0;
  }
  /* The default p and ul margins stacked on the column gap and left a blank band above the list. */
  .disclosure {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
    padding: var(--space-3);
    border: 1px solid var(--border-subtle);
    border-radius: var(--radius-md);
    background: var(--surface-raised);
    font-size: var(--text-sm);
  }
  .disclosure ul {
    margin: 0;
    padding-left: var(--space-4);
  }
  .disclosure li {
    overflow-wrap: anywhere;
  }
</style>
