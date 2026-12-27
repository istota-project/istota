<script lang="ts">
  import { tick } from 'svelte';
  import { deleteSecret, monarchLogin, type ServiceCard } from '$lib/api';
  import {
    Alert,
    Badge,
    Button,
    Card,
    ConfirmDialog,
    Field,
    FormStack,
    Input,
    Timestamp,
  } from '@minot/ui';
  import { notifySuccess } from '@minot/ui/stores/notices';

  /**
   * The Monarch Money connection: a sign-in, and what is left of it afterwards.
   *
   * Nothing typed here is stored. The server exchanges it for a session, and
   * that is what `service` reports on. One code field takes both of Monarch's
   * codes, the authenticator's and the one it mails to an unknown device; which
   * of the two it holds is what Monarch last asked for.
   */
  interface Props {
    service: ServiceCard;
    onChanged: () => Promise<void> | void;
  }

  let { service, onChanged }: Props = $props();

  let email = $state('');
  let password = $state('');
  let code = $state('');
  let challenge = $state<'' | 'email_otp' | 'mfa'>('');
  let codeError = $state('');
  let error = $state('');
  let busy = $state(false);
  let signingInAgain = $state(false);
  let confirmingDisconnect = $state(false);
  let codeInput = $state<HTMLInputElement>();

  const connected = $derived(service.status === 'configured');
  /** Monarch turned the stored session away at the last sync. */
  const refused = $derived(connected && !!service.refused);
  const showForm = $derived(!connected || refused || signingInAgain);

  const codeHelp = $derived.by(() => {
    if (challenge === 'email_otp') return `Monarch sent a code to ${email}. Enter it here.`;
    if (challenge === 'mfa') return 'Enter the code your authenticator app shows now.';
    return 'From your authenticator app. Leave it empty if your account has no MFA.';
  });

  function reset() {
    password = '';
    code = '';
    challenge = '';
    codeError = '';
    error = '';
    signingInAgain = false;
  }

  /** A changed account has no code on its way yet. */
  function accountEdited() {
    challenge = '';
    codeError = '';
  }

  async function signIn() {
    const sent = code.trim();
    const codes = challenge === 'email_otp' ? { emailOtp: sent } : { mfaTotp: sent };
    busy = true;
    error = '';
    codeError = '';
    try {
      const result = await monarchLogin(email.trim(), password, codes);
      if (result.status === 'ok') {
        reset();
        notifySuccess('Connected to Monarch Money');
        await onChanged();
      } else if (result.status === 'challenge') {
        const refused = !!sent && (challenge || 'mfa') === result.kind;
        challenge = result.kind;
        code = '';
        if (refused) {
          codeError =
            result.kind === 'email_otp'
              ? 'Monarch did not accept that code. Look for a newer mail.'
              : 'Monarch did not accept that code. Wait for the next one.';
        }
      } else {
        challenge = '';
        code = '';
        error = result.message || 'Could not sign in to Monarch.';
      }
    } catch (e) {
      error = e instanceof Error ? e.message : 'Could not sign in to Monarch.';
    } finally {
      busy = false;
    }
    if (challenge) {
      await tick();
      codeInput?.focus();
    }
  }

  // The dialog shows a failure and stays open.
  async function disconnect() {
    for (const field of service.fields) await deleteSecret(service.service, field.key);
    reset();
    await onChanged();
  }
</script>

<Card
  title={service.label}
  description="Brings your Monarch transactions into your ledger every day. Istota only reads from Monarch."
>
  {#snippet status()}
    {#if refused}
      <Badge variant="danger">Reconnect needed</Badge>
    {:else}
      <Badge variant={connected ? 'success' : 'neutral'}>
        {connected ? 'Connected' : 'Not connected'}
      </Badge>
    {/if}
  {/snippet}

  {#if refused}
    <Alert appearance="inline" variant="danger">
      Monarch no longer accepts the stored sign-in, so the daily sync fails. Sign in again to go on.
    </Alert>
  {/if}
  {#if showForm}
    <FormStack as="form" onsubmit={signIn} disabled={busy}>
      <Field label="Email">
        <Input
          type="email"
          autocomplete="off"
          bind:value={email}
          oninput={accountEdited}
          required
        />
      </Field>
      <Field
        label="Password"
        description="Used once to sign in and not stored. Istota keeps the session, encrypted."
      >
        <Input
          type="password"
          autocomplete="off"
          bind:value={password}
          oninput={accountEdited}
          required
        />
      </Field>
      <Field label="MFA code" optional={!challenge} description={codeHelp} error={codeError}>
        <Input
          inputmode="numeric"
          autocomplete="one-time-code"
          maxlength={6}
          bind:value={code}
          bind:ref={codeInput}
          required={!!challenge}
        />
      </Field>
      {#if error}<Alert appearance="inline" variant="danger" role="alert">{error}</Alert>{/if}
      <div class="hstack wrap">
        <Button type="submit" variant="primary" size="sm" loading={busy} loadingLabel="Signing in…">
          Sign in
        </Button>
        {#if signingInAgain}
          <Button variant="secondary" size="sm" disabled={busy} onclick={reset}>Cancel</Button>
        {:else if refused}
          {@render disconnectButton()}
        {/if}
      </div>
    </FormStack>
  {:else}
    {#if service.last_updated}
      <p class="signed-in">
        Signed in <Timestamp value={service.last_updated} format="datetime" />
      </p>
    {/if}
    <div class="hstack wrap">
      <Button variant="secondary" size="sm" onclick={() => (signingInAgain = true)}>
        Sign in again
      </Button>
      {@render disconnectButton()}
    </div>
  {/if}
</Card>

{#snippet disconnectButton()}
  <Button
    variant="secondary"
    size="sm"
    disabled={busy}
    onclick={() => (confirmingDisconnect = true)}
  >
    Disconnect
  </Button>
{/snippet}

<ConfirmDialog
  bind:open={confirmingDisconnect}
  title="Disconnect Monarch Money"
  message="The daily sync stops. Transactions that are already in your ledger stay. To connect again you need your Monarch password."
  confirmLabel="Disconnect"
  busyLabel="Disconnecting…"
  onConfirm={disconnect}
/>

<style>
  .signed-in {
    margin: 0;
    font-size: var(--text-sm);
  }
</style>
