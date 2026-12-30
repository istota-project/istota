<script lang="ts">
  import { getRoomGroup, putRoomGroup, putRoomRun, type RoomGroupLink } from '$lib/api';
  import { Button, Select, type SelectOption } from '@minot/ui';
  import { gapReason } from './roomGroupGap';

  interface Props {
    roomId: number;
    /** The viewer's own user id, so the host reads "Take it back". */
    userId?: string;
    /** The link or who runs the room changed, and with it who decides here. */
    onChanged?: () => void;
  }

  let { roomId, userId, onChanged }: Props = $props();

  let link = $state<RoomGroupLink | null>(null);
  let error = $state('');
  let saving = $state(false);
  let pane = $state<HTMLElement | null>(null);

  // The owner's room object is replaced on every refresh. A derived id is the
  // same value then, so the pane is not emptied under the button just pressed.
  const shownRoom = $derived(roomId);

  $effect(() => {
    const forRoom = shownRoom;
    link = null;
    error = '';
    getRoomGroup(forRoom)
      .then((l) => {
        if (forRoom === roomId) link = l;
      })
      .catch(() => {
        if (forRoom === roomId) error = 'Couldn’t load this room’s group.';
      });
  });

  // The current link stays in the list even when it is not one of the
  // caller's groups, so the select shows what the room holds.
  const options = $derived.by<SelectOption[]>(() => {
    if (!link) return [];
    const opts: SelectOption[] = [{ value: '', label: 'No group' }];
    for (const g of link.choices) opts.push({ value: g.group_id, label: g.display_name });
    if (link.group_id && !link.choices.some((g) => g.group_id === link?.group_id)) {
      opts.push({ value: link.group_id, label: link.group_name ?? link.group_id });
    }
    return opts;
  });

  const group = $derived(link?.group_name ?? link?.group_id ?? '');
  const handover = $derived(link?.handover ?? null);

  const runLine = $derived.by(() => {
    if (handover?.state === 'run') return `Run by the group ${group}`;
    if (handover?.state !== 'offered') return '';
    if (handover.step === 'accept' && handover.host)
      return `${handover.host.display_name} offered this room to ${group}`;
    return handover.owner_here === false
      ? `Waiting for an owner of ${group} to join this room and accept`
      : `Waiting for an owner of ${group} to accept`;
  });

  const stepLabel = $derived.by(() => {
    if (!handover?.step) return '';
    if (handover.step === 'offer') return 'Let the group run this room';
    if (handover.step === 'accept') return 'Accept';
    if (handover.state === 'offered') return 'Withdraw';
    if (!handover.host) return 'Give it back';
    return handover.host.user_id === userId
      ? 'Take it back'
      : `Give it back to ${handover.host.display_name}`;
  });

  // A step can leave none after it. The dialog answers a focused button going
  // away by focusing its first field, at the top, so the pane takes the focus.
  function show(next: RoomGroupLink) {
    if (!next.handover?.step && pane?.querySelector('.run')?.contains(document.activeElement))
      pane.focus({ preventScroll: true });
    link = next;
  }

  // Saved at once, like the grants: the link and who runs the room are their
  // own writes, not part of the settings PATCH.
  async function save(write: (id: number) => Promise<RoomGroupLink>) {
    if (saving) return;
    const forRoom = roomId;
    saving = true;
    error = '';
    try {
      const saved = await write(forRoom);
      if (forRoom === roomId) show(saved);
      onChanged?.();
    } catch (e) {
      if (forRoom !== roomId) return;
      error = e instanceof Error ? e.message : 'Couldn’t save that.';
      // Somebody else may have moved it on, so the step on offer is read again.
      const now = await getRoomGroup(forRoom).catch(() => null);
      if (now && forRoom === roomId) show(now);
    } finally {
      saving = false;
    }
  }

  function choose(value: string) {
    if (!link || value === (link.group_id ?? '')) return;
    void save((id) => putRoomGroup(id, value || null));
  }
</script>

<div class="group-link" bind:this={pane} tabindex="-1">
  {#if link?.managed}
    <!-- A group's own room: the link is the room's identity and cannot change. -->
    <p class="caption">
      Membership follows {group}. Members' turns here carry this group's memory.
      {#if link.manage_url}<a href={link.manage_url}>Open {group} in Groups</a>{/if}
    </p>
  {:else if link}
    <Select
      value={link.group_id ?? ''}
      {options}
      onValueChange={choose}
      ariaLabel="Group this room is linked to"
      disabled={!link.can_set || saving}
      fullWidth
    />
    <p class="caption">
      {#if link.gap}
        {gapReason(link.gap, group)}
      {:else if link.group_id}
        Members' turns here carry this group's memory, while everyone in the room is in the group
        and no guest is present.
      {:else}
        Link a group so members' turns here carry its memory.
      {/if}
      {#if !link.can_set && link.refusal}
        {link.refusal}
      {/if}
    </p>
    {#if handover && (runLine || handover.step)}
      <div class="run">
        {#if runLine}<span>{runLine}</span>{/if}
        {#if handover.step}
          <!-- Not disabled while saving, which would drop the focus; `save` ignores a second press. -->
          <Button
            size="sm"
            variant="secondary"
            onclick={() => save((id) => putRoomRun(id, handover.step !== 'release'))}
            >{stepLabel}</Button
          >
        {/if}
      </div>
      {#if handover.step === 'offer'}
        <p class="caption">
          Its owners decide the settings, and one of them takes over if you leave.
        </p>
      {:else if handover.step === 'accept'}
        <p class="caption">
          The group's owners then decide the settings, and one of them takes over if the host
          leaves.
        </p>
      {:else if handover.state === 'run' && handover.step === 'release' && !handover.host}
        <p class="caption">It then has no host until a member takes over.</p>
      {/if}
    {/if}
  {:else if !error}
    <p class="caption">Loading…</p>
  {/if}
  {#if error}<p class="form-error">{error}</p>{/if}
</div>

<style>
  p {
    margin: var(--space-1) 0 0;
  }

  .group-link:focus {
    outline: none;
  }

  .run {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: var(--space-2);
    margin-top: var(--space-2);
    font-size: var(--text-sm);
  }
</style>
