<script lang="ts" module>
  /** An add the viewer asked for, which still needs confirming. */
  export interface AddRequest {
    userId: string;
    displayName: string;
    messageCount: number;
  }
</script>

<script lang="ts">
  import { untrack } from 'svelte';
  import { invalidateNavUnreadCounts } from '$lib/stores/navUnread';
  import {
    getChatUsers,
    getRoomMembers,
    removeRoomMember,
    type DirectoryUser,
    type RoomMember,
    type RoomMembers,
  } from '$lib/api';
  import { Button, Select, type SelectOption } from '@minot/ui';

  interface Props {
    roomId: number;
    /** The viewer's own user id, so their row offers Leave rather than Remove. */
    userId?: string;
    /** A Talk-backed room takes its membership from Talk, which the server
     *  enforces; this only lets the pane say so instead of offering nothing. */
    talkBound?: boolean;
    /** "SMS" or "WhatsApp" for a private phone room, which has one reader and
     *  takes no members; the server refuses an add there. */
    phoneLabel?: string | null;
    /** Membership changed: the room's sharing state may have too. */
    onChanged?: () => void;
    /** The viewer left the room, which is no longer theirs to show. */
    onLeft?: () => void;
    /** The viewer picked someone to add. The owner confirms it, because the
     *  confirmation replaces the settings dialog this pane lives in. */
    onRequestAdd?: (request: AddRequest) => void;
    /** Why the owner's last confirmed add failed, shown beside the list. */
    addError?: string;
  }

  let {
    roomId,
    userId,
    talkBound = false,
    phoneLabel = null,
    onChanged,
    onLeft,
    onRequestAdd,
    addError = '',
  }: Props = $props();

  let data = $state<RoomMembers | null>(null);
  let directory = $state<DirectoryUser[]>([]);
  let error = $state('');
  let busy = $state(false);
  let pick = $state('');

  async function load() {
    error = '';
    const forRoom = roomId;
    try {
      const members = await getRoomMembers(forRoom);
      if (forRoom !== roomId) return;
      data = members;
      if (members.can_manage && !phoneLabel && !members.email_thread && !members.whatsapp_group) {
        const { users } = await getChatUsers();
        if (forRoom === roomId) directory = users;
      }
    } catch {
      if (forRoom === roomId) error = 'Couldn’t load this room’s members.';
    }
  }

  // Derived, so that a refresh replacing the owner's room object with the same
  // room does not empty the pane.
  const shownRoom = $derived(roomId);

  $effect(() => {
    void shownRoom;
    data = null;
    directory = [];
    pick = '';
    untrack(() => void load());
  });

  function canDrop(m: RoomMember): boolean {
    if (talkBound || !data || data.managed_by || m.is_owner) return false;
    if (data.whatsapp_group) return m.removable === true;
    return data.can_manage || m.user_id === userId;
  }

  const candidates = $derived<SelectOption[]>([
    { value: '', label: 'Add someone…' },
    ...directory
      .filter((u) => !data?.members.some((m) => m.user_id === u.user_id))
      .map((u) => ({ value: u.user_id, label: u.display_name })),
  ]);

  async function run(action: () => Promise<unknown>) {
    busy = true;
    error = '';
    try {
      await action();
      invalidateNavUnreadCounts();
      await load();
      onChanged?.();
    } catch (e) {
      error = e instanceof Error ? e.message : 'That didn’t work.';
    } finally {
      busy = false;
    }
  }

  // Leaving ends the viewer's access, so there is no listing to reload.
  async function leave() {
    busy = true;
    error = '';
    try {
      await removeRoomMember(roomId, userId!);
      invalidateNavUnreadCounts();
      onLeft?.();
    } catch (e) {
      error = e instanceof Error ? e.message : 'That didn’t work.';
    } finally {
      busy = false;
    }
  }

  function requestAdd() {
    const target = pick;
    if (!target) return;
    pick = '';
    onRequestAdd?.({
      userId: target,
      displayName: directory.find((u) => u.user_id === target)?.display_name ?? target,
      messageCount: data?.message_count ?? 0,
    });
  }
</script>

<div class="members">
  {#if data}
    <ul class="list-reset">
      {#each data.members as m (m.user_id)}
        <li>
          <span class="name">{m.display_name}</span>
          {#if m.is_owner && !data.managed_by}<span class="caption">created the room</span>{/if}
          {#if canDrop(m)}
            <button
              class="remove button-reset caption"
              type="button"
              disabled={busy}
              onclick={() =>
                m.user_id === userId ? leave() : run(() => removeRoomMember(roomId, m.user_id))}
            >
              {m.user_id === userId ? 'Leave' : 'Remove'}
            </button>
          {/if}
        </li>
      {/each}
    </ul>
    {#if data.managed_by}
      <!-- The group's members are the room's, so joining and leaving happen in
           Groups and nothing here changes the list. -->
      <p class="caption">
        Membership follows {data.managed_by.display_name}. Everyone in the group is in this room.
        <a href={data.managed_by.manage_url}>Manage membership in Groups</a>
      </p>
    {:else if talkBound}
      <p class="caption">Membership of a room on Nextcloud Talk is changed in Talk.</p>
    {:else if data.whatsapp_group}
      <p class="caption">Membership of a WhatsApp group’s room is changed in WhatsApp.</p>
    {:else if phoneLabel}
      <p class="caption">
        This {phoneLabel} transcript has one reader, so no one else can be added.
      </p>
    {:else if data.email_thread}
      <p class="caption">
        This is an email thread and belongs to its host. Others on the thread take part as
        correspondents, so no one can be added.
      </p>
    {:else if data.can_manage}
      <div class="add-row">
        <Select
          value={pick}
          options={candidates}
          onValueChange={(v) => (pick = v)}
          ariaLabel="Member to add"
          fullWidth
          disabled={busy}
        />
        <Button size="sm" disabled={!pick || busy} onclick={requestAdd}>Add</Button>
      </div>
    {/if}
  {:else if !error}
    <p class="caption">Loading…</p>
  {/if}
  {#if error || addError}<p class="form-error">{error || addError}</p>{/if}
</div>

<style>
  li {
    display: flex;
    align-items: center;
    gap: var(--space-2);
    padding: var(--space-1) 0;
    font-size: var(--text-sm);
  }
  .name {
    color: var(--text-primary);
  }
  .remove {
    margin-left: auto;
  }
  .remove:hover:not(:disabled) {
    color: var(--status-danger-fg);
  }
  .add-row {
    display: flex;
    gap: var(--space-2);
    align-items: center;
    margin-top: var(--space-2);
  }
  p {
    margin: var(--space-1) 0 0;
  }
</style>
