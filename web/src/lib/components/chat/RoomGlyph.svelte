<script lang="ts">
  /** What a room is, in the glyph before its name: the sidebar's rows and the
   * Archived pane's. */
  import { Cloud, EyeOff, MessageSquare, Users } from '@lucide/svelte';
  import { Icon } from '@minot/ui';
  import type { ChatRoom } from '$lib/api';
  import PhoneSurfaceIcon from './PhoneSurfaceIcon.svelte';
  import {
    INCOGNITO_ROOM_TITLE,
    isTalkRoom,
    isWhatsAppGroup,
    phoneRoomTitle,
    sharedRoomTitle,
  } from './roomGlyph';

  let { room }: { room: ChatRoom } = $props();
</script>

{#if room.incognito}
  <span
    class="room-origin"
    role="img"
    title={INCOGNITO_ROOM_TITLE}
    aria-label={INCOGNITO_ROOM_TITLE}
  >
    <Icon icon={EyeOff} size="sm" />
  </span>
{:else if room.shared && room.phone_surface !== 'whatsapp'}
  <!-- More than one human reads this room, so it outranks the origin glyph: who
       will see a message matters more than which surface mirrors it. The Talk
       fact moves into the title. -->
  <span
    class="room-origin shared"
    role="img"
    title={sharedRoomTitle(room)}
    aria-label={sharedRoomTitle(room)}
  >
    <Icon icon={Users} size="sm" />
  </span>
{:else if room.phone_surface}
  <!-- A WhatsApp group keeps its surface glyph over the shared one, and says it
       is shared in the title (ISSUE-584). -->
  <span
    class="room-origin phone"
    role="img"
    title={phoneRoomTitle(room)}
    aria-label={phoneRoomTitle(room)}
  >
    <PhoneSurfaceIcon surface={room.phone_surface} group={isWhatsAppGroup(room)} />
  </span>
{:else if isTalkRoom(room)}
  <span class="room-origin talk" title="Also on Nextcloud Talk">
    <Icon icon={Cloud} size="sm" />
  </span>
{:else}
  <span class="room-origin" title="Web room">
    <Icon icon={MessageSquare} size="sm" />
  </span>
{/if}

<style>
  .room-origin {
    flex-shrink: 0;
    display: inline-flex;
    align-items: center;
    color: var(--text-dim);
  }
  .room-origin.talk {
    color: var(--accent-amber);
  }
  .room-origin.shared {
    color: var(--accent-blue);
  }
</style>
