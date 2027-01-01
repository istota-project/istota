<script lang="ts">
  import { onMount } from 'svelte';
  import { base } from '$app/paths';
  import { AuthError, getMailAccounts, type MailAccountsSettings } from '$lib/api';
  import {
    Badge,
    Card,
    CopyField,
    Field,
    Input,
    Select,
    type SelectOption,
    SettingsLayout,
  } from '@minot/ui';
  import { notifyError } from '@minot/ui/stores/notices';
  import { formatList, parseList } from '@minot/ui/ui/parse';
  import { AliasesCard, MailAccountsCard, MailModelFields } from '$lib/components/settings';
  import { getCurrentUser } from '$lib/userContext';
  import { getUserSettings } from '$lib/settings/userSettingsContext';
  import { isManaged, managedBadge, MANAGED_BADGE } from '$lib/settings/managed';
  import {
    belowFloor,
    isOutboundPolicy,
    policyDescription,
    policyLabel,
  } from '$lib/mail/outboundPolicy';
  import {
    answersUnknownSenders,
    answerUnknownOptions,
    choiceValue,
    correspondentUserMdOptions,
    storedValue,
  } from '$lib/mail/correspondence';

  const identity = getCurrentUser();
  const settings = getUserSettings();
  const profile = $derived(settings.profile);

  // Null on an install with no mailbox, which has no such address.
  const botAddress = $derived(identity.user.contact?.email ?? null);
  const sharedAddress = $derived(identity.user.contact?.shared_address ?? null);
  const ownAddresses = $derived(profile?.email_addresses ?? []);

  // Sending mail. `''` is bits-ui's "nothing picked", so unset gets a key of
  // its own. A stored value the server no longer offers (below a floor raised
  // since, or unknown) stays listed, disabled, so the select can show it.
  const DEFAULT_POLICY = 'default';
  const mailFloor = $derived(profile?.outbound_approval_floor ?? 'untrusted');
  const mailDefault = $derived(profile?.outbound_approval_default ?? mailFloor);
  const mailPolicyOptions = $derived.by((): SelectOption[] => {
    const offered = profile?.outbound_approval_options ?? [];
    const stored = profile?.outbound_approval ?? '';
    const values = stored && !offered.includes(stored) ? [...offered, stored] : offered;
    return values.map((value) => ({
      value: value || DEFAULT_POLICY,
      label: value
        ? policyLabel(value)
        : `Use the default for this server (${policyLabel(mailDefault)})`,
      description: isOutboundPolicy(value)
        ? policyDescription(value, profile?.thread_grant_idle_days)
        : isOutboundPolicy(mailDefault) && !value
          ? policyDescription(mailDefault, profile?.thread_grant_idle_days)
          : 'Not a level this server knows, so the default applies.',
      disabled: !offered.includes(value),
    }));
  });
  const mailFloorLine = $derived(
    belowFloor('off', mailFloor)
      ? `This server requires at least: ${policyLabel(mailFloor)}.`
      : undefined,
  );

  // Mail from other people. The profile default follows the answering choice
  // as it stands in the form, so changing the first select renames the second's
  // default before anything is saved.
  const answeringUnknown = $derived(
    answersUnknownSenders(
      profile?.answer_unknown_senders,
      profile?.answer_unknown_senders_default ?? false,
    ),
  );
  const unknownSenderOptions = $derived(
    answerUnknownOptions(
      profile?.answer_unknown_senders_default ?? false,
      'Use the default for this server',
    ),
  );
  const profileOnTurnOptions = $derived(
    correspondentUserMdOptions(!!profile?.unmonitored || !answeringUnknown, 'Use the default'),
  );

  // Connected mail accounts have their own switch, `[mail_accounts] enabled`:
  // off, the listing is a 404. `'shown'` keeps a card that loaded once on
  // screen through a later failed reload.
  let accountsState: 'pending' | 'off' | 'shown' = $state('pending');
  let accounts: MailAccountsSettings | null = $state(null);
  let accountsError = $state('');
  const googleOn = $derived(identity.user.features.google_workspace_enabled === true);

  async function loadAccounts() {
    try {
      accounts = await getMailAccounts();
      accountsError = '';
      accountsState = 'shown';
    } catch (e) {
      if ((e as { status?: number }).status === 404) {
        accounts = null;
        accountsState = 'off';
      } else {
        accountsFailed(e);
      }
    }
  }

  // A refresh after a change that fails leaves the list on screen and says so
  // out of band; a first load that fails has only the card to say it in.
  function accountsFailed(e: unknown) {
    if (e instanceof AuthError) {
      identity.expireSession();
      return;
    }
    const message = (e as Error).message || 'The mail accounts could not be loaded.';
    if (accounts) notifyError(message);
    else accountsError = message;
    accountsState = 'shown';
  }

  onMount(() => void loadAccounts());
</script>

{#snippet gmailNote()}
  {#if googleOn}
    <p class="caption">
      Gmail is read through your <a href="{base}/settings/connections">Google connection</a>.
    </p>
  {/if}
{/snippet}

<SettingsLayout loading={settings.loading} error={settings.error} info={settings.info}>
  {#if botAddress && profile}
    <Card title="Your Istota address">
      <CopyField label="Address" value={botAddress} />
      <p class="caption own-addresses">
        {#if ownAddresses.length}
          Write to it from {ownAddresses.join(', ')}.
          <a href="{base}/settings">Change</a>
        {:else}
          Istota does not know your own address yet. <a href="{base}/settings">Add it</a>
        {/if}
      </p>
    </Card>
  {/if}

  {#if sharedAddress}
    <Card title="Shared address">
      <CopyField label="Address" value={sharedAddress} />
      <p class="caption">
        For newsletters. Every user can read the mail sent here, and Istota does not answer it.
      </p>
    </Card>
  {/if}

  <AliasesCard />

  {#if profile}
    <Card title="Mail from other people">
      <!-- Absent on a server that predates the two settings. -->
      {#if profile.answer_unknown_senders_default !== undefined}
        <Field
          label="Mail from people you don't know"
          badge={managedBadge(profile, 'answer_unknown_senders')}
          description="The first mail someone sends to your Istota address."
          hint="Spam, bulk mail and mail over the limits is filed without an answer and listed for you once a day. Mail Istota should not answer alone is passed on to you. Mail that claims to be from you and mail from flagged senders is still held, and people added to an existing thread are still asked about. Replies follow your Sending mail setting, and a thread started this way is never treated as one you're part of."
        >
          <Select
            value={choiceValue(profile.answer_unknown_senders)}
            options={unknownSenderOptions}
            fullWidth
            disabled={isManaged(profile, 'answer_unknown_senders')}
            onValueChange={(v) => {
              if (profile) profile.answer_unknown_senders = storedValue(v);
            }}
          />
        </Field>
        <Field
          label="Your profile on correspondents' turns"
          badge={managedBadge(profile, 'correspondent_user_md')}
          description="Whether Istota reads your USER.md and skill notes to answer someone else."
          hint="This is for mail here and in scheduled jobs. Threads Istota started by answering someone you don't know always leave them out unless you choose Include."
        >
          <Select
            value={choiceValue(profile.correspondent_user_md)}
            options={profileOnTurnOptions}
            fullWidth
            disabled={isManaged(profile, 'correspondent_user_md')}
            onValueChange={(v) => {
              if (profile) profile.correspondent_user_md = storedValue(v);
            }}
          />
        </Field>
      {/if}
      <Field
        label="Trusted email senders"
        badge={managedBadge(profile, 'trusted_email_senders')}
        description="Read without asking you. Separate with commas; *@example.com also works."
        hint="Mail to them goes out without asking you too, unless you chose to be asked before every mail."
      >
        <Input
          type="text"
          disabled={isManaged(profile, 'trusted_email_senders')}
          value={formatList(profile.trusted_email_senders)}
          oninput={(e) => {
            if (profile)
              profile.trusted_email_senders = parseList(
                (e.currentTarget as HTMLInputElement).value,
              );
          }}
        />
      </Field>
      <Field
        label="Quiet email senders"
        badge={managedBadge(profile, 'quiet_email_senders')}
        description="Filed, and nothing else happens."
      >
        <Input
          type="text"
          disabled={isManaged(profile, 'quiet_email_senders')}
          value={formatList(profile.quiet_email_senders)}
          oninput={(e) => {
            if (profile)
              profile.quiet_email_senders = parseList((e.currentTarget as HTMLInputElement).value);
          }}
        />
      </Field>
    </Card>

    <!-- Absent on a server that predates the user's own setting. -->
    {#if profile.outbound_approval_options}
      <Card title="Sending mail" description="Mail to your own addresses never waits for approval.">
        {#snippet status()}
          {#if isManaged(profile, 'outbound_approval')}<Badge size="sm">{MANAGED_BADGE}</Badge>{/if}
        {/snippet}
        <Field label="Approval" description={mailFloorLine}>
          <Select
            value={profile.outbound_approval || DEFAULT_POLICY}
            options={mailPolicyOptions}
            fullWidth
            disabled={isManaged(profile, 'outbound_approval')}
            onValueChange={(v) => {
              if (profile) profile.outbound_approval = v === DEFAULT_POLICY ? '' : v;
            }}
          />
        </Field>
      </Card>
    {/if}
  {/if}

  <!-- Absent on a server that predates the setting. -->
  {#if profile?.mail_model !== undefined}
    <Card
      title="Model for mail"
      description="Used for all your mail. A thread with a model of its own keeps it."
    >
      <MailModelFields
        value={profile.mail_model}
        stored={settings.savedProfile?.mail_model ?? ''}
        badge={managedBadge(profile, 'mail_model')}
        disabled={isManaged(profile, 'mail_model')}
        onChange={(next) => {
          if (profile) profile.mail_model = next;
        }}
      />
    </Card>
  {/if}

  {#if accountsState === 'shown'}
    <MailAccountsCard
      settings={accounts}
      loadError={accountsError}
      onReload={loadAccounts}
      onSaved={loadAccounts}
      onError={accountsFailed}
      note={gmailNote}
    />
  {:else if accountsState === 'off' && googleOn}
    <Card title="Mail accounts">
      {@render gmailNote()}
    </Card>
  {/if}
</SettingsLayout>

<style>
  .own-addresses {
    overflow-wrap: anywhere;
  }
</style>
