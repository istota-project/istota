<script lang="ts">
  import { setCurrentUser } from '$lib/userContext';
  import { setUserSettings } from '$lib/settings/userSettingsContext';
  import type { User } from '$lib/api';
  import PushCard from './PushCard.svelte';
  setCurrentUser({
    user: { username: 'alice', features: {} } as unknown as User,
    live: true,
    reload: async () => true,
    expireSession: () => {},
  });
  setUserSettings({
    profile: null,
    savedProfile: null,
    allModules: [],
    allSkills: [],
    loading: false,
    error: '',
    info: '',
    reload: async () => {},
  });
</script>

<PushCard />
