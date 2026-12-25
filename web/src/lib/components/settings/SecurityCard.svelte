<script lang="ts">
  import { base } from '$app/paths';
  import { AuthError, changePassword, signOutEverywhere, type UserAuth } from '$lib/api';
  import { forgetLastUserId } from '$lib/offline/lastUser';
  import { Alert, Button, ConfirmDialog, Input, Card, Field, FormStack } from '@minot/ui';

  interface Props {
    auth?: UserAuth;
    onSignedOut: () => void;
    /** How to leave the page. Injected because jsdom refuses to navigate. */
    navigate?: (url: string) => void;
  }
  let {
    auth,
    onSignedOut,
    navigate = (url: string) => {
      window.location.href = url;
    },
  }: Props = $props();
  let currentPassword = $state('');
  let newPassword = $state('');
  let confirmPassword = $state('');
  let busy = $state(false);
  let error = $state('');
  let mismatch = $state('');
  let confirmingSignOut = $state(false);

  const hasLogin = $derived(!!auth?.can_change_password || !!auth?.can_set_password);
  const description = $derived.by(() => {
    if (auth?.can_change_password)
      return 'Changing your password signs you out of every session, including this tab.';
    if (auth?.can_set_password)
      return 'Your account has no password yet. To set one, request a password link using your login email below.';
    return undefined;
  });

  // Awaited by the dialog, which shows a failure and stays open.
  async function signOutAll() {
    try {
      await signOutEverywhere();
    } catch (e) {
      // Refused before anything ended, so the other devices are still signed in.
      if (e instanceof AuthError)
        throw new Error(
          'This session had already ended, so nothing else was signed out. Log in and try again.',
        );
      throw e;
    }
    // By the address `LogoutButton` leaves by, for the reason given there.
    forgetLastUserId();
    navigate(`${base}/logout`);
  }

  async function submit(event: SubmitEvent) {
    event.preventDefault();
    if (busy) return;
    error = '';
    mismatch = '';
    if (newPassword !== confirmPassword) {
      mismatch = 'Passwords must match.';
      return;
    }
    busy = true;
    try {
      await changePassword(currentPassword, newPassword);
      currentPassword = newPassword = confirmPassword = '';
      onSignedOut();
    } catch (e) {
      if (e instanceof AuthError) onSignedOut();
      else error = (e as Error).message || 'Password could not be changed.';
    } finally {
      busy = false;
    }
  }
</script>

{#if auth && auth.method !== 'none'}
  <Card title="Security" {description}>
    {#if hasLogin}
      <Field label="Login email">
        <Input type="email" value={auth.email ?? ''} autocomplete="username" readonly />
      </Field>
    {/if}
    {#if auth.can_change_password}
      <FormStack as="form" onsubmit={submit} disabled={busy}>
        <Field label="Current password">
          <Input
            type="password"
            autocomplete="current-password"
            bind:value={currentPassword}
            required
          />
        </Field>
        <Field label="New password">
          <Input type="password" autocomplete="new-password" bind:value={newPassword} required />
        </Field>
        <Field label="Confirm new password" error={mismatch}>
          <Input
            type="password"
            autocomplete="new-password"
            bind:value={confirmPassword}
            required
          />
        </Field>
        {#if error}<Alert appearance="inline" variant="danger" role="alert">{error}</Alert>{/if}
        <div class="actions hstack wrap">
          <Button
            type="submit"
            variant="primary"
            size="sm"
            loading={busy}
            loadingLabel="Changing password…">Change password</Button
          >
        </div>
      </FormStack>
    {:else if auth.can_set_password}
      <div class="actions hstack wrap">
        <Button href="{base}/auth/reset" variant="secondary" size="sm">Set a password</Button>
      </div>
    {/if}
    <p class="description">
      Lost a phone, or signed in on a computer you no longer use? End every session of your account
      at once.
    </p>
    <div class="actions hstack wrap">
      <Button variant="secondary" size="sm" onclick={() => (confirmingSignOut = true)}
        >Sign out everywhere</Button
      >
    </div>
  </Card>

  <ConfirmDialog
    bind:open={confirmingSignOut}
    title="Sign out everywhere"
    message="You will be signed out in every browser and on every phone, here too. A phone gets no notifications and cannot send notes or recordings until you sign in on it again."
    confirmLabel="Sign out"
    busyLabel="Signing out…"
    onConfirm={signOutAll}
  />
{/if}
