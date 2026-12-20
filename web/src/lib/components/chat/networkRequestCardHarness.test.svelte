<script lang="ts">
  import { setCurrentUser } from '$lib/userContext';
  import type { NetworkRequest, User } from '$lib/api';
  import NetworkRequestCard from './NetworkRequestCard.svelte';
  let {
    request,
    onChanged = () => {},
  }: {
    request: NetworkRequest;
    onChanged?: () => void;
  } = $props();
  setCurrentUser({
    user: { username: 'alice', features: {} } as unknown as User,
    live: true,
    reload: async () => true,
    expireSession: () => {},
  });
</script>

<NetworkRequestCard {request} {onChanged} />
