<script lang="ts">
  import type { Snippet } from 'svelte';
  import { Badge } from '@minot/ui';
  import UserAvatar from '$lib/components/UserAvatar.svelte';

  let {
    userId,
    displayName,
    isAdmin = false,
    badges,
  }: {
    userId: string;
    displayName: string;
    isAdmin?: boolean;
    /** More badges after the admin one, a word or two each. */
    badges?: Snippet;
  } = $props();
</script>

<span class="user-cell" title={userId}>
  <span class="user-face">
    <UserAvatar kind="user" {userId} label={displayName || userId} />
  </span>
  <span class="who">
    <span class="username">{displayName || userId}</span>
    {#if isAdmin}<Badge size="sm" class="admin-badge">admin</Badge>{/if}
    {@render badges?.()}
  </span>
</span>

<style>
  .user-cell {
    display: flex;
    align-items: center;
    min-width: 0;
  }
  .user-face {
    --avatar-size: 1.5rem;
    display: flex;
    flex: 0 0 auto;
    margin-right: var(--space-2);
  }
  /* The name is what the row is for: in a narrow column the badge goes below
     it and a long name takes a second line, and neither cuts it. */
  .who {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--space-1) var(--space-2);
    min-width: 0;
  }
  .username {
    font-weight: var(--weight-medium);
    overflow-wrap: anywhere;
  }
  /* The bot's amber marks the role, a kind rather than a severity. */
  .user-cell :global(.admin-badge) {
    flex-shrink: 0;
    --badge-bg: color-mix(in srgb, var(--accent-amber) 18%, transparent);
    --badge-fg: var(--accent-amber);
  }
</style>
