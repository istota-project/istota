<script lang="ts">
  /** The chat page's Archived pane: the rooms this user archived, to open or
   * bring back. */
  import { Button, EmptyState, KebabMenu, ListRow, Timestamp } from '@minot/ui';
  import { dateTimeAttribute } from '@minot/ui/dateFormat';
  import type { ChatRoom } from '$lib/api';
  import { roomColorVar } from '$lib/roomColors';
  import RoomGlyph from './RoomGlyph.svelte';
  import type { RoomMenuItem } from './roomMenu';

  let {
    rooms,
    menu,
    onOpen,
    onUnarchive,
  }: {
    /** The one archived last first. */
    rooms: ChatRoom[];
    menu: (room: ChatRoom) => RoomMenuItem[];
    onOpen: (id: number) => void;
    onUnarchive: (room: ChatRoom) => void;
  } = $props();

  /** Null for a date that cannot be read, which the row then leaves out. */
  function dateOptions(at: string | null | undefined): Intl.DateTimeFormatOptions | null {
    const iso = dateTimeAttribute(at);
    if (!iso) return null;
    const thisYear = new Date(iso).getFullYear() === new Date().getFullYear();
    return { day: 'numeric', month: 'short', ...(thisYear ? {} : { year: 'numeric' }) };
  }
</script>

<section class="archived-rooms" aria-label="Archived rooms">
  {#if rooms.length}
    <ul class="list-reset content-frame">
      {#each rooms as room (room.id)}
        {@const options = dateOptions(room.archived_at)}
        <li>
          <ListRow
            class="archived-row"
            tint={roomColorVar(room.color) ?? undefined}
            title={room.name}
            onclick={() => onOpen(room.id)}
            meta={options ? archivedOn : undefined}
          >
            {#snippet icon()}<RoomGlyph {room} />{/snippet}
            {room.name}
            {#snippet trailing()}
              <Button
                variant="secondary"
                size="sm"
                class="touch-target"
                ariaLabel={`Unarchive ${room.name}`}
                onclick={() => onUnarchive(room)}>Unarchive</Button
              >
              <KebabMenu ariaLabel="Room actions" items={menu(room)} />
            {/snippet}
          </ListRow>
          {#snippet archivedOn()}
            <span class="caption"
              >Archived <Timestamp value={room.archived_at} options={options ?? undefined} /></span
            >
          {/snippet}
        </li>
      {/each}
    </ul>
  {:else}
    <EmptyState title="No archived rooms">
      Archive a room from its menu. It stays here, with no alerts, until you unarchive it.
    </EmptyState>
  {/if}
</section>

<style>
  .archived-rooms {
    flex: 1;
    min-height: 0;
    display: flex;
    flex-direction: column;
    overflow-y: auto;
    overscroll-behavior: contain;
    padding: var(--space-2) max(var(--space-2), var(--safe-right))
      max(var(--space-4), var(--safe-bottom)) max(var(--space-2), var(--safe-left));
    /* A row's Unarchive sits beside its kebab, so both take a finger's height. */
    --touch-target-h: var(--touch-comfort);
  }
</style>
