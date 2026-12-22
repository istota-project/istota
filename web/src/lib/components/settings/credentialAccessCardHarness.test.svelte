<script lang="ts">
  import { setCurrentUser } from '$lib/userContext';
  import type { NetworkSubject, OfferedCredential, User } from '$lib/api';
  import CredentialAccessCard from './CredentialAccessCard.svelte';
  let {
    subject,
    offered,
    onChanged = () => {},
  }: {
    subject: NetworkSubject;
    offered: OfferedCredential[] | null;
    onChanged?: () => void;
  } = $props();
  setCurrentUser({
    user: { username: 'alice', features: {} } as unknown as User,
    live: true,
    reload: async () => true,
    expireSession: () => {},
  });
</script>

<CredentialAccessCard {subject} {offered} {onChanged} />
