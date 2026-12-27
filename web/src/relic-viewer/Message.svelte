<script lang="ts">
  /** The page where there is no relic to show: refused, a browser too old for the frame, a lost file, a link that ended. */
  import { Button } from '@minot/ui';
  import PublicPage from '$lib/components/public/PublicPage.svelte';
  import type { MessageView } from './view';

  let { view, back = null }: { view: MessageView; back?: string | null } = $props();

  const titles = {
    refused: 'You can’t open this page',
    old_browser: 'This browser can’t open this page',
    missing: 'This page’s file is gone',
    ended: 'This link opens nothing',
  };
</script>

<PublicPage botName={view.bot_name} title={titles[view.state]}>
  {#if view.state === 'refused'}
    <p class="message">
      Sign in if it is yours or was shared with you. If you are signed in already, it may no longer
      be shared: ask whoever owns it. For a page of your own, you can also ask {view.bot_name} for a link
      that opens it on this device.
    </p>
    <Button variant="primary" href={view.sign_in}>Sign in</Button>
  {:else if view.state === 'old_browser'}
    <p class="message">
      Pages made by {view.bot_name} need a newer browser. If yours is up to date, open this address over
      https.
    </p>
  {:else if view.state === 'ended'}
    <p class="message">
      The page may no longer be shared, or the address may be incomplete. Ask whoever sent it to
      you.
    </p>
  {:else}
    <p class="message">Ask {view.bot_name} to save it again. What you saved in it is kept.</p>
  {/if}
  {#if back}
    <Button variant="secondary" href={back}>Back to {view.bot_name}</Button>
  {/if}
</PublicPage>

<style>
  .message {
    margin: 0;
    text-align: center;
  }
</style>
