<script lang="ts">
  import { onMount } from 'svelte';
  import { base } from '$app/paths';
  import { AuthError, getMailAccounts, type MailAccountsSettings } from '$lib/api';
  import {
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
  import { isManaged, managedBadge } from '$lib/settings/managed';
  import {
    belowFloor,
    isOutboundPolicy,
    policyDescription,
    policyLabel,
    resolvePolicy,
  } from '$lib/mail/outboundPolicy';
  import {
    answersUnknownSenders,
    answerUnknownOptions,
    choiceValue,
    correspondentUserMdOptions,
    firstMailOutcome,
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
      label: value ? policyLabel(value) : `Default (${policyLabel(mailDefault)})`,
      description: isOutboundPolicy(value)
        ? policyDescription(value, profile?.thread_grant_idle_days)
        : value
          ? 'Not a level this server knows, so the default applies.'
          : undefined,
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
    answerUnknownOptions(profile?.answer_unknown_senders_default ?? false, 'Default'),
  );
  const profileOnTurnOptions = $derived(
    correspondentUserMdOptions(!!profile?.unmonitored || !answeringUnknown, 'Default'),
  );
  const outcome = $derived(
    firstMailOutcome(
      answeringUnknown,
      resolvePolicy(profile?.outbound_approval ?? '', mailDefault, mailFloor),
    ),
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
    <!-- Each half is absent on a server that predates it. -->
    {@const reading = profile.answer_unknown_senders_default !== undefined}
    {@const sending = !!profile.outbound_approval_options}
    {#if reading || sending}
      <Card title="When Istota asks you">
        {#if reading}
          <Field
            label="First mail from someone new"
            badge={managedBadge(profile, 'answer_unknown_senders')}
            hint="Spam, bulk mail and mail over the limits is filed and listed for you once a day. Mail that needs you is passed on. You are still asked about mail that claims to be from you, flagged senders, and new people on an existing thread."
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
        {/if}
        {#if sending}
          <Field
            label="Sending mail"
            badge={managedBadge(profile, 'outbound_approval')}
            description={mailFloorLine}
            hint="Replies and new mail alike. Mail to your own addresses never waits. Mail you are not asked about can also agree to a time, a price or a commitment."
          >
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
        {/if}
        {#if reading && sending}
          <p class="caption" aria-live="polite">{outcome}</p>
        {/if}
      </Card>
    {/if}

    <Card title="Mail from other people">
      <Field
        label="Trusted email senders"
        badge={managedBadge(profile, 'trusted_email_senders')}
        description="Separate with commas; *@example.com also works."
        hint="Their mail is read without asking you. Mail to them goes out without asking you too, unless you chose to be asked before every mail."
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
      {#if reading}
        <Field
          label="What Istota remembers about you"
          badge={managedBadge(profile, 'correspondent_user_md')}
          description="If used, a sender can ask for anything in it."
          hint="Your USER.md and your additions to skills, for mail that other people wrote, in scheduled jobs too. Threads Istota started by answering someone new leave them out unless you choose to use them."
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
    </Card>
  {/if}

  <!-- Absent on a server that predates the setting. -->
  {#if profile?.mail_model !== undefined}
    <Card
      title="Model for answering mail"
      description="For mail sent to your Istota address, by you or anyone else. Chats and scheduled jobs are not affected."
    >
      <MailModelFields
        value={profile.mail_model}
        stored={settings.savedProfile?.mail_model ?? ''}
        badge={managedBadge(profile, 'mail_model')}
        hint="A thread with a model of its own keeps it."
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
