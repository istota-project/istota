<script lang="ts">
  import { page } from '$app/state';
  import SetPassword from '$lib/components/public/SetPassword.svelte';

  const token = page.url.searchParams.get('token') ?? '';
</script>

<SetPassword {token} />
