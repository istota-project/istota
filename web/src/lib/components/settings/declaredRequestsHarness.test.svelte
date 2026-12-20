<script lang="ts">
  import { setCurrentUser } from '$lib/userContext';
  import type { NetworkSubject, User } from '$lib/api';
  import DeclaredRequests from './DeclaredRequests.svelte';
  let {
    subject,
    heading,
    onChanged = () => {},
    onDecided,
    expireSession = () => {},
  }: {
    subject: NetworkSubject;
    heading?: string;
    onChanged?: () => void;
    onDecided?: (decision: 'approved' | 'denied', entries: string[]) => void;
    expireSession?: () => void;
  } = $props();
  setCurrentUser({
    user: { username: 'alice', features: {} } as unknown as User,
    live: true,
    reload: async () => true,
    expireSession: () => expireSession(),
  });
</script>

<DeclaredRequests {subject} {heading} {onChanged} {onDecided} />
