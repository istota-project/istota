<script lang="ts">
  import { setCurrentUser } from '$lib/userContext';
  import type { User } from '$lib/api';
  import Relics from './+page.svelte';
  let { expireSession = () => {} }: { expireSession?: () => void } = $props();
  setCurrentUser({
    user: { username: 'alice', bot_name: 'Octo', features: { relics: true } } as unknown as User,
    live: true,
    reload: async () => true,
    expireSession: () => expireSession(),
  });
</script>

<Relics />
