<script lang="ts">
  import {
    Badge,
    Button,
    ConfirmDialog,
    Field,
    FormStack,
    Select,
    type SelectOption,
    Card,
    Checkbox,
    Input,
    MultiSelect,
    ToggleGroup,
    SettingsLayout,
  } from '@minot/ui';
  import FolderPicker from '$lib/components/FolderPicker.svelte';
  import { normalizeExternalTurnDisplay } from '$lib/stores/externalTurns';
  import { deviceModel, shellAtLeast, shellRunsServiceWorker } from '$lib/platform/native';
  import { appConnectionAvailable, openAppSettings } from '$lib/platform/nativeConnection';
  import { notifyError } from '@minot/ui/stores/notices';
  import { clearOfflineData } from '$lib/offline/clear';
  import { fontSize, setFontSize, type FontSize } from '$lib/stores/fontSize';
  import { theme, setTheme, type Theme } from '$lib/stores/theme';
  import { getUserSettings } from '$lib/settings/userSettingsContext';
  import { formatList, parseList } from '@minot/ui/ui/parse';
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

  const settings = getUserSettings();
  const profile = $derived(settings.profile);
  let pickingFolder = $state(false);

  // What a text message may use. The defaults are fixed; a stored name the
  // server no longer offers stays listed so it can be unchecked, and each
  // toggle adds or removes one name, leaving the rest of the stored list alone.
  const smsDefaults = $derived(profile?.weak_turn_options?.defaults ?? []);
  const smsAddable = $derived.by(() => {
    const choices = profile?.weak_turn_options?.choices ?? [];
    const stale = (profile?.weak_turn_scopes ?? []).filter(
      (name) => !choices.includes(name) && !smsDefaults.includes(name),
    );
    return [...choices, ...new Set(stale)];
  });

  function toggleSmsScope(name: string, on: boolean) {
    if (!profile) return;
    const current = profile.weak_turn_scopes ?? [];
    profile.weak_turn_scopes = on
      ? [...current, name]
      : current.filter((stored) => stored !== name);
  }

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
  const othersManaged = $derived(
    isManaged(profile, 'answer_unknown_senders') || isManaged(profile, 'correspondent_user_md'),
  );
  const profileOnTurnOptions = $derived(
    correspondentUserMdOptions(!answeringUnknown, 'Use the default'),
  );

  // Appearance. Both are client-local (localStorage, per browser), so they
  // apply on change with no Save step and no round-trip. Theme is also on the
  // header toggle — this is the same store, so the two stay in sync.
  const themeOptions: SelectOption[] = [
    { value: 'dark', label: 'Dark (default)' },
    { value: 'light', label: 'Light' },
  ];

  const fontSizeOptions: SelectOption[] = [
    { value: 'small', label: 'Small' },
    { value: 'medium', label: 'Medium (default)' },
    { value: 'large', label: 'Large' },
  ];

  // Labelled by what the reader gets, not by the stored token: "collapsed"
  // names the mechanism, and the choice being made is about how much of a
  // stranger's text sits in the transcript.
  const EXTERNAL_TURN_DISPLAY_OPTIONS: SelectOption[] = [
    { value: 'full', label: 'Show the whole message' },
    { value: 'collapsed', label: 'Sender, subject and first line (default)' },
    { value: 'hidden', label: 'Sender and subject only' },
  ];

  // The app's own settings (0.12.0). Settings' App settings entry opens the same screen, and
  // the app icon's quick action is the route that works when this page cannot
  // load. The card is titled with the device it describes.
  const appSettingsOffered = appConnectionAvailable();
  const device = deviceModel();

  async function showAppSettings() {
    try {
      await openAppSettings();
    } catch {
      notifyError(
        'Could not open App settings. Long-press the Istota icon and choose the settings item.',
      );
    }
  }

  // Offline storage (ISSUE-202). Shown only in a shell that installs a service
  // worker, which is what makes this more than a cache-clearing button: a
  // worker can serve a document from a build the server has deleted, and there
  // is no reload out of that. `shellAtLeast('0.10.0')` is the version that
  // declares the app-bound domains WebKit needs before it will run one at all,
  // so an older app is offered nothing it could act on. In a browser there is
  // no worker and the page reload the user already knows is the whole remedy.
  const offlineDataClearable = shellAtLeast('0.10.0');
  // The generic shell (0.12.0) has no service worker, so what it keeps is the
  // cached rooms and messages only, and it cannot open without a connection.
  const offlineAppStored = shellRunsServiceWorker();
  let confirmingClearOffline = $state(false);
  let clearingOffline = $state(false);

  // A full reload rather than a refetch, and it is the point of the action
  // rather than a flourish: the running page was served by the worker being
  // unregistered, and its module graph is the one being cleared. Reloading is
  // what makes the next document come from the network.
  //
  // Withheld when the stored data is still there. The row exists to escape a
  // state the user can see, so reloading over a clear that did nothing would
  // present the failure as the fix — and a reload takes the report away with
  // it. The other two steps are counted rather than reported: a worker that
  // was never registered and an origin with no caches are the ordinary case,
  // not a failure.
  async function clearOfflineStorage() {
    confirmingClearOffline = false;
    clearingOffline = true;
    let cleared = false;
    try {
      cleared = (await clearOfflineData()).database;
    } finally {
      clearingOffline = false;
    }
    if (!cleared) {
      settings.error =
        'Could not clear the offline data. Close the app’s other tabs and try again.';
      return;
    }
    window.location.reload();
  }
</script>

<SettingsLayout
  description="How Istota looks on this device and behaves for your account."
  loading={settings.loading}
  error={settings.error}
  info={settings.info}
>
  {#if profile}
    <Card
      title="Appearance"
      description="Stored in this browser and applied immediately — no Save needed."
    >
      <Field label="Theme" hint="Also on the toggle in the header.">
        <Select
          value={$theme}
          options={themeOptions}
          ariaLabel="Theme"
          fullWidth
          onValueChange={(v) => setTheme(v as Theme)}
        />
      </Field>
      <Field
        label="Text size"
        hint="Scales the whole interface. Small is the original, denser size; large steps it up further for easier reading."
      >
        <Select
          value={$fontSize}
          options={fontSizeOptions}
          ariaLabel="Text size"
          fullWidth
          onValueChange={(v) => setFontSize(v as FontSize)}
        />
      </Field>
    </Card>

    <Card title="Preferences" description="How Istota behaves for your account.">
      <Field
        label="Show unread counts in navigation"
        checkbox
        badge={managedBadge(profile, 'show_nav_unread_badges')}
        hint="Show unread counts beside Chat, Briefings and Feeds."
      >
        <Checkbox
          bind:checked={profile.show_nav_unread_badges}
          disabled={isManaged(profile, 'show_nav_unread_badges')}
        />
      </Field>
      <Field
        label="Mark chat messages read in All and Unread"
        checkbox
        badge={managedBadge(profile, 'chat_read_on_view')}
        hint="Messages you scroll past in All, Unread and Starred count as read, and their rooms' unread counts go down. Off: only opening a room marks it read."
      >
        <Checkbox
          bind:checked={profile.chat_read_on_view}
          disabled={isManaged(profile, 'chat_read_on_view')}
        />
      </Field>
      <Field
        label="Trusted email senders (fnmatch patterns, comma-separated)"
        badge={managedBadge(profile, 'trusted_email_senders')}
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
        label="Quiet email senders (filed silently — no task; fnmatch patterns, comma-separated)"
        badge={managedBadge(profile, 'quiet_email_senders')}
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
      <Field
        label="Disabled skills"
        badge={managedBadge(profile, 'disabled_skills')}
        hint="Skills are on by default. Pick one to turn it off for your account."
      >
        <!-- A stored name the list no longer offers still shows as a chip and is
             saved back unchanged, since the picks are the stored list itself. -->
        <MultiSelect
          value={profile.disabled_skills || []}
          options={settings.allSkills.map((name) => ({ value: name, label: name }))}
          onValueChange={(next) => {
            if (profile) profile.disabled_skills = next;
          }}
          disabled={isManaged(profile, 'disabled_skills')}
          placeholder="Search skills to turn off…"
          emptyLabel="All skills are on."
          ariaLabel="Disabled skills"
        />
      </Field>
      {#if settings.allModules.length > 0}
        <Field
          label="Disabled modules"
          badge={managedBadge(profile, 'disabled_modules')}
          hint="Modules are on by default. Select one to turn it off: its tab is hidden and its scheduled jobs pause."
        >
          <ToggleGroup
            type="multiple"
            label="Disabled modules"
            disabled={isManaged(profile, 'disabled_modules')}
            value={profile.disabled_modules || []}
            options={settings.allModules.map((m) => ({ value: m, label: m }))}
            onValueChange={(next) => {
              if (profile) profile.disabled_modules = next as string[];
            }}
          />
        </Field>
      {/if}
      <Field
        label="Email from outside, in chat"
        badge={managedBadge(profile, 'external_turn_display')}
        hint="How much of a message that arrived from an external correspondent is shown inline in the chat transcript. The turn itself always appears — this decides how much of its text comes with it."
      >
        <Select
          value={profile.external_turn_display || 'collapsed'}
          options={EXTERNAL_TURN_DISPLAY_OPTIONS}
          ariaLabel="External email display"
          fullWidth
          disabled={isManaged(profile, 'external_turn_display')}
          onValueChange={(v) => {
            if (profile) profile.external_turn_display = normalizeExternalTurnDisplay(v);
          }}
        />
      </Field>
    </Card>

    <!-- Absent on a server that predates the user's own setting. -->
    {#if profile.outbound_approval_options}
      <Card
        title="Sending mail"
        description="Whether mail Istota writes for you waits for your approval before it goes out. Mail to your own addresses never waits."
      >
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

    <!-- Absent on a server that predates the two settings. -->
    {#if profile.answer_unknown_senders_default !== undefined}
      <Card
        title="Mail from other people"
        description="How Istota handles mail other people write to you: to your Istota address, and in accounts a scheduled job answers."
      >
        {#snippet status()}
          {#if othersManaged}<Badge size="sm">{MANAGED_BADGE}</Badge>{/if}
        {/snippet}
        <Field
          label="Mail from people you don't know"
          description="Applies to the first mail someone sends to your Istota address. Mail that claims to be from you and mail from flagged senders is still held; mail over your volume limit or from quiet senders is filed without an answer. People added to an existing thread are still asked about. Replies follow your Sending mail setting, and a thread started this way is never treated as one you're part of."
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
          description="When Istota answers someone else's mail, here or in a scheduled job, it can read your USER.md and skill notes. Threads Istota started by answering someone you don't know always leave them out unless you choose Include."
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
      </Card>
    {/if}

    <!-- Hidden with no number bound; the stored list stays and applies again
         once one is. -->
    {#if profile.sms_number_bound}
      <Card
        title="Text messages"
        description="SMS cannot prove who sent a text, so a text reaches only what is checked here. Anything else is done from the web, Talk or WhatsApp."
      >
        {#snippet status()}
          {#if isManaged(profile, 'weak_turn_scopes')}<Badge size="sm">{MANAGED_BADGE}</Badge>{/if}
        {/snippet}
        <FormStack legend="Always available" gap={2}>
          {#each smsDefaults as name (name)}
            <Field label={name} checkbox>
              <Checkbox checked disabled />
            </Field>
          {/each}
        </FormStack>
        <FormStack legend="You can add" gap={2} disabled={isManaged(profile, 'weak_turn_scopes')}>
          {#each smsAddable as name (name)}
            <Field
              label={name}
              checkbox
              description={profile.weak_turn_options?.choices.includes(name)
                ? undefined
                : 'Not available to you now, so it has no effect.'}
            >
              <Checkbox
                checked={(profile.weak_turn_scopes ?? []).includes(name)}
                onchange={(on) => toggleSmsScope(name, on)}
              />
            </Field>
          {:else}
            <p class="caption">Nothing else can be added.</p>
          {/each}
        </FormStack>
      </Card>
    {/if}

    <!-- The id is the target the app's "Open settings" lands on. -->
    <div id="quick-notes">
      <Card
        title="Quick notes"
        description="Where a new note is saved: New note on the app icon, and New note in a browser."
      >
        <Field
          label="Folder"
          badge={managedBadge(profile, 'quick_notes_folder')}
          description="A folder in My files. If it does not exist yet, the first note creates it."
        >
          <div class="hstack folder-row">
            <Input
              readonly
              monospace
              value={profile.quick_notes_folder ?? ''}
              placeholder="Not set"
              class="folder-value"
            />
            <Button
              variant="secondary"
              size="sm"
              disabled={isManaged(profile, 'quick_notes_folder')}
              onclick={() => (pickingFolder = true)}>Choose…</Button
            >
            {#if profile.quick_notes_folder && !isManaged(profile, 'quick_notes_folder')}
              <Button
                variant="secondary"
                size="sm"
                ariaLabel="Clear the quick notes folder"
                onclick={() => {
                  if (profile) profile.quick_notes_folder = null;
                }}>Clear</Button
              >
            {/if}
          </div>
        </Field>
      </Card>
    </div>

    <FolderPicker
      bind:open={pickingFolder}
      start={profile.quick_notes_folder}
      title="Quick notes folder"
      description="New notes are saved in the folder you choose."
      onPick={(path) => {
        if (profile) profile.quick_notes_folder = path;
      }}
    />
  {/if}

  <!-- Outside the `{#if profile}` block above, deliberately: the profile
       fetch is the first thing that fails when the app cannot reach the
       server, and a cache gone wrong is a reason it might not. A row that
       disappears exactly when it is needed is not an escape hatch. -->
  {#if appSettingsOffered}
    <Card title={device} description="Server, location tracking and notifications on this device.">
      <div class="card-actions">
        <Button variant="secondary" size="sm" onclick={showAppSettings}>App settings</Button>
      </div>
    </Card>
  {/if}

  {#if offlineDataClearable}
    <Card
      title="Offline data"
      description={offlineAppStored
        ? 'What this app keeps on the device so it opens and reads without a connection: the app itself, your room list, and the recent messages of the rooms you have opened.'
        : 'What this app keeps on the device: your room list and the recent messages of the rooms you have opened. The app itself is not stored, so it needs a connection to open.'}
    >
      <p class="description">
        {#if offlineAppStored}
          Clearing it takes the app back to a first install: it is downloaded again the next time
          you open it, and each room's messages are fetched again when you open the room.
        {:else}
          Clearing it means each room's messages are fetched again when you open the room.
        {/if}
        Messages waiting to send are kept, but a file held with one is not.
      </p>
      <div class="card-actions">
        <Button
          variant="secondary"
          size="sm"
          onclick={() => (confirmingClearOffline = true)}
          loading={clearingOffline}
          loadingLabel="Clearing…"
        >
          Clear offline data
        </Button>
      </div>
    </Card>
  {/if}

  <ConfirmDialog
    bind:open={confirmingClearOffline}
    title="Clear offline data"
    message={offlineAppStored
      ? 'Are you sure? The app and its saved messages are downloaded again the next time you open each room, which needs a connection. Messages waiting to send are kept — a file held with one is not.'
      : 'Are you sure? Saved messages are downloaded again the next time you open each room, which needs a connection. Messages waiting to send are kept — a file held with one is not.'}
    confirmLabel="Clear"
    onConfirm={clearOfflineStorage}
  />
</SettingsLayout>

<style>
  .card-actions {
    display: flex;
    gap: var(--space-2);
  }

  .folder-row :global(.folder-value) {
    flex: 1;
    min-width: 0;
  }
</style>
