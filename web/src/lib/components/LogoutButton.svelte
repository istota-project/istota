<script lang="ts">
  import { base } from '$app/paths';
  import { LogOut } from '@lucide/svelte';
  import { Icon, ConfirmDialog } from '@minot/ui';
  import { signOut } from '$lib/api';
  import { forgetLastUserId } from '$lib/offline/lastUser';
  import { signOutOfApp } from '$lib/platform/nativeConnection';
  import { notifyError } from '@minot/ui/stores/notices';

  interface Props {
    /** How to leave the page. Injected because jsdom refuses to navigate. */
    navigate?: (url: string) => void;
  }

  // A real navigation, not `goto`: it tears down every store and stream that
  // holds something of the user who left. It goes by /istota/logout, which
  // redirects to the sign-in page, because the Mac app takes that load as the
  // user's wish to stay signed out.
  let {
    navigate = (url: string) => {
      window.location.href = url;
    },
  }: Props = $props();

  let confirming = $state(false);

  // Awaited by the dialog, which stays open with the message if this throws:
  // nothing may say "logged out" while the server still takes the session.
  async function logout() {
    await signOut();
    // The offline cache's last-user pointer goes with the session (ISSUE-202).
    // It is what a cold launch with no connection reads the cache by, so
    // leaving it behind would paint the departed user's rooms and transcripts
    // for whoever signs in next — and the expired-session path clears it for
    // exactly this reason. Signing out is the deliberate version of the same
    // event, and the more likely one on a device that changes hands.
    forgetLastUserId();
    navigate(`${base}/logout`);
  }

  // The generic iOS app (0.12.0) asks natively and then stops tracking, removes
  // the notification enrollment and clears this page's data, which ending the
  // session alone would leave bound to the account. Its own question replaces the
  // dialog below, so the user is asked once. Cancel is not an error.
  async function start() {
    let outcome;
    try {
      outcome = await signOutOfApp();
    } catch {
      notifyError('Could not sign out here. Open App settings to sign out.');
      return;
    }
    if (outcome === 'signed-out') forgetLastUserId();
    else if (outcome === 'unavailable') confirming = true;
  }
</script>

<!--
  Logout is gated: the control sits next to the menu trigger and both are small
  touch targets, so a mistap would otherwise end the session and lose the view
  (ISSUE-209). The dialog is the guard; the enlarged hit areas in app.css are
  the other half.
-->
<button
  type="button"
  class="nav-icon-btn touch-target logout-btn"
  onclick={start}
  title="Log out"
  aria-label="Log out"
>
  <Icon icon={LogOut} size="sm" />
</button>

<ConfirmDialog
  bind:open={confirming}
  title="Log out"
  message="Are you sure you want to log out? You will need to sign in again to get back in."
  confirmLabel="Log out"
  busyLabel="Logging out…"
  onConfirm={logout}
/>

<style>
  /* Everything but the resting color is the shared `.nav-icon-btn` rule in
     app.css, alongside its two neighbours in the nav. */
  .logout-btn {
    color: var(--text-dim);
  }
</style>
