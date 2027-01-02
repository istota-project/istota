<script lang="ts">
  import { onMount } from 'svelte';
  import {
    AuthError,
    AdminUserWriteError,
    getAdminUser,
    updateAdminUser,
    resetAdminUserWhatsApp,
    setAdminUserIdentity,
    type AdminUserDetail,
    type AdminUserProfile,
    type StepUpProof,
  } from '$lib/api';
  import {
    Alert,
    Badge,
    Button,
    ToggleGroup,
    ConfirmDialog,
    Field,
    FormStack,
    Input,
    Modal,
    MultiSelect,
    Select,
    type SelectOption,
    Checkbox,
    Timestamp,
  } from '@minot/ui';
  import { changedFields } from '@minot/ui/ui/changedFields';
  import { formatList, parseList } from '@minot/ui/ui/parse';
  import { ADMIN_MANAGED_BADGE, adminManagedHint } from '$lib/settings/managed';
  import { timezoneOptions } from '$lib/settings/timezones';
  import { signInStateLabel } from '$lib/admin/signInState';
  import { MailModelFields, StepUpDialog, isStepUpRefusal } from '$lib/components/settings';
  import AnswersToFields from './AnswersToFields.svelte';
  import { answersToIncomplete, answersToKind, showsOwnAddress } from './answersTo';
  import ScopeWideningField from './ScopeWideningField.svelte';
  import { adminPolicyLabel, belowFloor } from '$lib/mail/outboundPolicy';
  import {
    answersUnknownSenders,
    answerUnknownOptions,
    choiceValue,
    correspondentUserMdOptions,
    storedValue,
  } from '$lib/mail/correspondence';
  import { notifySuccess } from '@minot/ui/stores/notices';

  /**
   * One user's settings, for an admin. Mounted for one open and unmounted on
   * close, like `CredentialFormModal`, so every field starts from the server.
   *
   * Two saves on purpose: the footer Save sends the changed fields to the
   * PATCH, and the Login section has its own button, because attaching or
   * changing a login email signs the user out and can send mail — side
   * effects a field save must never carry. That button asks the admin to
   * confirm who they are first.
   */
  interface Props {
    userId: string;
    onClose: () => void;
    /** Something the users table shows may have changed. */
    onChanged: () => void;
    onSignedOut: () => void;
  }

  let { userId, onClose, onChanged, onSignedOut }: Props = $props();

  type Form = AdminUserProfile & { whatsapp_number: string; develop: boolean };

  // Same rule the server applies; the server still decides.
  const E164 = /^\+[1-9][0-9]{7,14}$/;
  // `''` is bits-ui's "nothing picked" value, so the default gets a key of its own.
  const DEFAULT_POLICY = 'default';
  const WORKER_FIELDS = [
    ['max_foreground_workers', 'Foreground workers'],
    ['max_background_workers', 'Background workers'],
  ] as const;
  const zoneOptions = timezoneOptions();

  let open = $state(true);
  let detail = $state<AdminUserDetail | null>(null);
  let loadError = $state('');
  let form = $state<Form | null>(null);
  let snapshot = $state('');
  let busy = $state(false);
  let banner = $state('');
  let errors: Record<string, string> = $state({});
  let confirmDiscard = $state(false);
  let confirmReset = $state(false);

  let loginEmail = $state('');
  let loginInvite = $state(false);
  let addOverride = $state<boolean | null>(null);
  let loginBusy = $state(false);
  let loginError = $state('');
  let loginNote = $state('');
  let confirmingLogin = $state(false);

  function formFrom(d: AdminUserDetail): Form {
    return {
      ...d.profile,
      whatsapp_number: d.whatsapp.number,
      develop: !!d.permissions?.includes('develop'),
    };
  }

  /** Take a fresh server answer without losing edits the admin has not saved:
   *  a login save or a WhatsApp reset changes the stored record under an open
   *  form. */
  function adopt(next: AdminUserDetail, keepEdits: boolean) {
    const pending = keepEdits && form ? changedFields(form, snapshot) : {};
    const stored = formFrom(next);
    // An address the server added (the login save's append) joins an unsaved
    // edit of the list rather than being overwritten by it.
    if (pending.email_addresses && detail) {
      const before = new Set(detail.profile.email_addresses.map((a) => a.toLowerCase()));
      const mine = new Set(pending.email_addresses.map((a) => a.toLowerCase()));
      const added = stored.email_addresses.filter(
        (a) => !before.has(a.toLowerCase()) && !mine.has(a.toLowerCase()),
      );
      pending.email_addresses = [...pending.email_addresses, ...added];
    }
    detail = next;
    snapshot = JSON.stringify(stored);
    form = { ...stored, ...pending };
  }

  function resetLogin(d: AdminUserDetail) {
    loginEmail = d.identity?.email ?? '';
    loginInvite = !d.identity;
    addOverride = null;
  }

  function failed(e: unknown, fallback: string): string {
    if (e instanceof AuthError) {
      onSignedOut();
      return '';
    }
    return e instanceof Error && e.message ? e.message : fallback;
  }

  onMount(async () => {
    try {
      const d = await getAdminUser(userId);
      adopt(d, false);
      resetLogin(d);
    } catch (e) {
      loadError = failed(e, 'The user could not be loaded.');
    }
  });

  // Only the changed fields go to the PATCH, so an untouched `timezone` cannot
  // undo a travel update written since the form loaded (ISSUE-096).
  const patch = $derived(form ? changedFields(form, snapshot) : {});
  const dirty = $derived(Object.keys(patch).length > 0);
  const storedLogin = $derived(detail?.identity?.email ?? '');
  const typedLogin = $derived(loginEmail.trim());
  const loginDirty = $derived(typedLogin !== '' && typedLogin.toLowerCase() !== storedLogin);
  const changingLogin = $derived(!!detail?.identity && loginDirty);
  const alreadyListed = $derived(
    !!detail?.profile.email_addresses.some((a) => a.toLowerCase() === typedLogin.toLowerCase()),
  );
  const addToAddresses = $derived(addOverride ?? !alreadyListed);

  const smsInvalid = $derived(!!form?.sms_phone_number && !E164.test(form.sms_phone_number));
  const whatsappInvalid = $derived(!!form?.whatsapp_number && !E164.test(form.whatsapp_number));
  const showSms = $derived(
    !!detail && (detail.options.sms_enabled || detail.profile.sms_phone_number !== ''),
  );
  const showWhatsApp = $derived(
    !!detail &&
      (detail.options.whatsapp_enabled ||
        detail.whatsapp.number !== '' ||
        detail.whatsapp.status !== 'unbound'),
  );
  const mayDevelop = $derived(!!detail?.permissions?.includes('develop'));
  const alwaysDevelops = $derived(!!detail?.holds_every_permission);
  const showDevelop = $derived(!!detail?.options.developer_enabled || mayDevelop);
  const whatsappHasIdentity = $derived(
    ['enrolled', 'opted_out', 'held'].includes(detail?.whatsapp.status ?? ''),
  );

  const locked = (field: string) => !!detail?.managed.includes(field);
  const badge = (field: string) => (locked(field) ? ADMIN_MANAGED_BADGE : undefined);
  const hint = (field: string, otherwise?: string) =>
    locked(field) ? adminManagedHint(userId, field) : otherwise;

  const policyOptions = $derived.by((): SelectOption[] => {
    if (!detail) return [];
    const floor = detail.options.outbound_approval_floor;
    // An older backend names no default; unset then resolved to the floor.
    const fallback = detail.options.outbound_approval_default ?? floor;
    const stored = detail.profile.outbound_approval;
    return detail.options.outbound_approval.map((value) => ({
      value: value || DEFAULT_POLICY,
      label: value ? adminPolicyLabel(value) : `Deployment default (${adminPolicyLabel(fallback)})`,
      // Below the floor is refused, unless it is what is already stored.
      disabled: value !== stored && belowFloor(value, floor),
    }));
  });

  const waitsMinutes = $derived(
    detail &&
      form &&
      !answersUnknownSenders(
        form.answer_unknown_senders,
        detail.options.answer_unknown_senders_default ?? false,
      )
      ? (detail.options.confirmation_timeout_minutes ?? null)
      : null,
  );
  const unfinished = $derived(
    smsInvalid || whatsappInvalid || answersToIncomplete(form?.answers_to),
  );

  // Absent on a backend that predates the two correspondence settings.
  const showCorrespondence = $derived(
    !!detail?.options.answer_unknown_senders && !!detail?.options.correspondent_user_md,
  );
  const unknownSenderOptions = $derived(
    answerUnknownOptions(
      detail?.options.answer_unknown_senders_default ?? false,
      'Deployment default',
    ),
  );
  const profileOnTurnOptions = $derived(
    correspondentUserMdOptions(
      !!form?.answers_to ||
        !answersUnknownSenders(
          form?.answer_unknown_senders,
          detail?.options.answer_unknown_senders_default ?? false,
        ),
      'Default',
    ),
  );

  const correspondentOptions = $derived(
    (detail?.options.correspondent_scopes ?? []).map((name) => ({
      value: name,
      label: name === 'web' ? 'web (search and fetch)' : name,
    })),
  );

  const weakTurnOptions = $derived(
    (detail?.options.weak_turn_options.choices ?? []).map((name) => ({ value: name, label: name })),
  );

  const whatsappStatus = $derived.by(() => {
    const w = detail?.whatsapp;
    if (!w) return { label: '', variant: 'neutral' as const };
    if (w.status === 'held') return { label: 'On hold', variant: 'warn' as const };
    if (w.status === 'opted_out') return { label: 'Opted out', variant: 'warn' as const };
    if (w.status === 'awaiting_first_message')
      return { label: 'Waiting for first message', variant: 'info' as const };
    if (w.status === 'enrolled') {
      const provider = w.provider?.includes('baileys')
        ? ' · Baileys'
        : w.provider?.includes('cloud')
          ? ' · Cloud API'
          : '';
      return { label: `Enrolled${provider}`, variant: 'success' as const };
    }
    return { label: 'Unbound', variant: 'neutral' as const };
  });

  /** Whether a field's `error` slot is on screen to report a refusal. */
  function showsError(field: string): boolean {
    if (field === 'sms_phone_number' || field === 'weak_turn_scopes') return showSms;
    if (field === 'whatsapp_number') return showWhatsApp;
    if (field === 'develop') return showDevelop;
    if (field === 'answers_to') return !!detail?.options.answers_to;
    if (field === 'answers_to_room')
      return (
        !!detail?.options.answers_to &&
        !alwaysDevelops &&
        answersToKind(form?.answers_to) === 'group'
      );
    if (field === 'send_from_own_address')
      return (
        !!detail?.options.own_address &&
        showsOwnAddress(
          form?.answers_to,
          { value: detail.profile.answers_to, on: detail.profile.send_from_own_address },
          alwaysDevelops,
        )
      );
    if (field === 'disabled_modules') return !!detail?.options.modules.length;
    if (field === 'disabled_skills') return !!detail?.options.skills.length;
    return !!form && field in form;
  }

  function requestClose() {
    if (busy || loginBusy) {
      open = true;
      return;
    }
    if (dirty || loginDirty) {
      open = true;
      confirmDiscard = true;
      return;
    }
    open = false;
    onClose();
  }

  function discard() {
    confirmDiscard = false;
    open = false;
    onClose();
  }

  async function save() {
    if (!form || busy || !dirty || unfinished) return;
    busy = true;
    banner = '';
    errors = {};
    const body = { ...patch };
    // The room is one of the group's, so the server takes the two together.
    if ('answers_to' in body || 'answers_to_room' in body) {
      body.answers_to = form.answers_to;
      body.answers_to_room = form.answers_to_room;
    }
    if (typeof body.sms_phone_number === 'string')
      body.sms_phone_number = body.sms_phone_number.trim();
    if (typeof body.whatsapp_number === 'string')
      body.whatsapp_number = body.whatsapp_number.trim();
    try {
      const next = await updateAdminUser(userId, body);
      notifySuccess(`Saved settings for ${detail?.profile.display_name || userId}.`);
      onChanged();
      if (loginDirty) {
        // The typed login email is not part of this save; closing here would
        // drop it without the discard question.
        adopt(next, false);
        return;
      }
      open = false;
      onClose();
    } catch (e) {
      if (e instanceof AdminUserWriteError && e.fields.length) {
        errors = Object.fromEntries(e.fields.map((f) => [f, e.message]));
        // A field with no error slot on screen would otherwise report nothing.
        if (!e.fields.some(showsError)) banner = e.message;
      } else {
        banner = failed(e, 'The settings could not be saved.');
      }
    } finally {
      busy = false;
    }
  }

  async function refresh() {
    try {
      adopt(await getAdminUser(userId), true);
    } catch {
      // The error the caller is already showing is the one that matters.
    }
  }

  async function saveLogin(proof: StepUpProof) {
    if (!detail || loginBusy || !loginDirty) return;
    loginBusy = true;
    loginError = loginNote = '';
    try {
      const next = await setAdminUserIdentity(
        userId,
        {
          email: typedLogin,
          invite: loginInvite,
          add_to_addresses: addToAddresses,
        },
        proof,
      );
      adopt(next, true);
      resetLogin(next);
      loginNote =
        next.addresses_skipped === 'managed'
          ? 'Login email saved. It was not added to the email addresses, which are set by the deployment.'
          : 'Login email saved.';
      onChanged();
    } catch (e) {
      // The confirmation dialog shows its own refusals and stays open.
      if (isStepUpRefusal(e)) throw e;
      loginError = failed(e, 'The login email could not be saved.');
      // A failed invitation still saved the identity (the 502 says so).
      await refresh();
      onChanged();
    } finally {
      loginBusy = false;
    }
  }

  async function resetWhatsApp() {
    confirmReset = false;
    banner = '';
    try {
      adopt(await resetAdminUserWhatsApp(userId), true);
    } catch (e) {
      banner = failed(e, 'The WhatsApp identity could not be reset.');
    }
  }
</script>

<Modal
  bind:open
  title={detail ? `Settings for ${detail.profile.display_name || userId}` : 'User settings'}
  width="560px"
  onOpenChange={(next) => {
    if (!next) requestClose();
  }}
>
  {#if loadError}
    <Alert appearance="inline" variant="danger" role="alert">{loadError}</Alert>
  {:else if !detail || !form}
    <p class="caption">Loading…</p>
  {:else}
    <div class="editor">
      {#if banner}<Alert appearance="inline" variant="danger" role="alert">{banner}</Alert>{/if}

      <FormStack gap={4} disabled={busy}>
        <section class="editor-section vstack" aria-labelledby="admin-user-identity">
          <h3 id="admin-user-identity" class="micro-label">Identity</h3>
          <Field label="User ID">
            <Input value={userId} readonly monospace />
          </Field>
          {#if detail.is_admin}
            <p class="hstack wrap">
              <Badge size="sm">Admin</Badge><span class="caption">Set in the admins file.</span>
            </p>
          {/if}
          <Field
            label="Display name"
            badge={badge('display_name')}
            hint={hint('display_name')}
            error={errors.display_name}
          >
            <Input
              bind:value={form.display_name}
              disabled={locked('display_name')}
              invalid={!!errors.display_name}
            />
          </Field>
          {#if form.full_name !== undefined}
            <Field
              label="Full name"
              badge={badge('full_name')}
              hint={hint(
                'full_name',
                'The name on email the bot sends as this user. With none, the display name is used.',
              )}
              error={errors.full_name}
            >
              <Input
                bind:value={form.full_name}
                disabled={locked('full_name')}
                invalid={!!errors.full_name}
              />
            </Field>
          {/if}
          <Field
            label="Timezone (IANA)"
            badge={badge('timezone')}
            hint={hint(
              'timezone',
              'The same setting the user changes on their own settings page; the last save wins.',
            )}
            error={errors.timezone}
          >
            <Select
              value={form.timezone || 'UTC'}
              options={zoneOptions}
              ariaLabel="Timezone"
              fullWidth
              disabled={locked('timezone')}
              onValueChange={(v) => {
                if (form) form.timezone = v;
              }}
            />
          </Field>
        </section>

        <fieldset
          class="editor-section vstack login-fields"
          disabled={loginBusy}
          aria-labelledby="admin-user-login"
        >
          <h3 id="admin-user-login" class="micro-label">Login</h3>
          <p class="login-state">
            {#if detail.identity}
              <span>{detail.identity.email}</span>
              <span class="caption"
                >{signInStateLabel(detail.identity, detail.identity.state)} · last login <Timestamp
                  value={detail.identity.last_login_at}
                  format="relative"
                  empty="never"
                /></span
              >
            {:else}
              <span class="caption">{signInStateLabel(null, undefined)}: no login email.</span>
            {/if}
          </p>
          {#if detail.options.email_login_enabled}
            <Field
              label="Login email"
              warning={changingLogin
                ? 'Changing the login email signs this user out everywhere and voids outstanding links.'
                : undefined}
              error={loginError || undefined}
            >
              <Input
                type="email"
                bind:value={loginEmail}
                autocomplete="off"
                invalid={!!loginError}
              />
            </Field>
            <Field label="Also add to email addresses" checkbox>
              <Checkbox
                checked={addToAddresses}
                disabled={alreadyListed}
                onchange={(on) => (addOverride = on)}
              />
            </Field>
            <Field label="Send invitation" checkbox>
              <Checkbox bind:checked={loginInvite} />
            </Field>
            {#if loginNote}<Alert appearance="inline" variant="success" role="status"
                >{loginNote}</Alert
              >{/if}
            <div class="form-actions">
              <Button
                variant="secondary"
                size="sm"
                onclick={() => (confirmingLogin = true)}
                loading={loginBusy}
                disabled={!loginDirty}
                >{detail.identity ? 'Change login email' : 'Attach login email'}</Button
              >
            </div>
            <p class="caption">
              Invitations, password resets, signing out, disabling and removing the login are in the
              user’s row menu.
            </p>
          {:else}
            <p class="caption">Email sign-in is not enabled, so no login email can be attached.</p>
          {/if}
        </fieldset>

        <section class="editor-section vstack" aria-labelledby="admin-user-email">
          <h3 id="admin-user-email" class="micro-label">Email</h3>
          <Field
            label="Email addresses (comma-separated)"
            badge={badge('email_addresses')}
            hint={hint('email_addresses', 'Inbound mail from these addresses is this user’s.')}
            error={errors.email_addresses}
          >
            <Input
              value={formatList(form.email_addresses)}
              disabled={locked('email_addresses')}
              invalid={!!errors.email_addresses}
              oninput={(e) => {
                if (form)
                  form.email_addresses = parseList((e.currentTarget as HTMLInputElement).value);
              }}
            />
          </Field>
          <Field
            label="Trusted senders (fnmatch patterns, comma-separated)"
            badge={badge('trusted_email_senders')}
            hint={hint('trusted_email_senders')}
            error={errors.trusted_email_senders}
          >
            <Input
              value={formatList(form.trusted_email_senders)}
              disabled={locked('trusted_email_senders')}
              invalid={!!errors.trusted_email_senders}
              oninput={(e) => {
                if (form)
                  form.trusted_email_senders = parseList(
                    (e.currentTarget as HTMLInputElement).value,
                  );
              }}
            />
          </Field>
          <Field
            label="Quiet senders (filed silently, comma-separated)"
            badge={badge('quiet_email_senders')}
            hint={hint('quiet_email_senders')}
            error={errors.quiet_email_senders}
          >
            <Input
              value={formatList(form.quiet_email_senders)}
              disabled={locked('quiet_email_senders')}
              invalid={!!errors.quiet_email_senders}
              oninput={(e) => {
                if (form)
                  form.quiet_email_senders = parseList((e.currentTarget as HTMLInputElement).value);
              }}
            />
          </Field>
          <Field
            label="Outbound approval"
            badge={badge('outbound_approval')}
            hint={hint(
              'outbound_approval',
              `This server requires at least: ${adminPolicyLabel(detail.options.outbound_approval_floor)}. Looser values are not available.`,
            )}
            error={errors.outbound_approval}
          >
            <Select
              value={form.outbound_approval || DEFAULT_POLICY}
              options={policyOptions}
              ariaLabel="Outbound approval"
              fullWidth
              disabled={locked('outbound_approval')}
              onValueChange={(v) => {
                if (form)
                  form.outbound_approval = (
                    v === DEFAULT_POLICY ? '' : v
                  ) as AdminUserProfile['outbound_approval'];
              }}
            />
          </Field>
          {#if showCorrespondence}
            <Field
              label="First mail from someone new"
              badge={badge('answer_unknown_senders')}
              hint={hint(
                'answer_unknown_senders',
                'A first mail to their Istota address from someone with no trust and no thread. Whether the reply then waits is Outbound approval. Self-claims and flagged senders are still held. Spam, bulk mail, mail over the limits and mail from quiet senders is filed without an answer, and mail Istota should not answer alone is passed on.',
              )}
              error={errors.answer_unknown_senders}
            >
              <Select
                value={choiceValue(form.answer_unknown_senders)}
                options={unknownSenderOptions}
                ariaLabel="First mail from someone new"
                fullWidth
                disabled={locked('answer_unknown_senders')}
                onValueChange={(v) => {
                  if (form) form.answer_unknown_senders = storedValue(v);
                }}
              />
            </Field>
            <Field
              label="What Istota remembers about them"
              badge={badge('correspondent_user_md')}
              hint={hint(
                'correspondent_user_md',
                'Their USER.md and additions to skills, for mail that other people wrote, in scheduled jobs too. A sender can ask for what is in them.',
              )}
              error={errors.correspondent_user_md}
            >
              <Select
                value={choiceValue(form.correspondent_user_md)}
                options={profileOnTurnOptions}
                ariaLabel="What Istota remembers about them"
                fullWidth
                disabled={locked('correspondent_user_md')}
                onValueChange={(v) => {
                  if (form) form.correspondent_user_md = storedValue(v);
                }}
              />
            </Field>
          {/if}
          {#if form.mail_model !== undefined}
            <MailModelFields
              label="Model for answering mail"
              value={form.mail_model}
              stored={detail.profile.mail_model ?? ''}
              badge={badge('mail_model')}
              hint={hint(
                'mail_model',
                'For mail sent to their Istota address, by them or anyone else. A thread with a model of its own keeps it.',
              )}
              error={errors.mail_model}
              disabled={locked('mail_model')}
              onChange={(next) => {
                if (form) form.mail_model = next;
              }}
            />
          {/if}
          <ScopeWideningField
            label="Also available to mail from others"
            subject="Mail someone else wrote"
            defaults={detail.options.correspondent_default_scopes}
            risk="Whoever sends it can ask for anything added here, writes included."
            value={form.correspondent_scopes}
            options={correspondentOptions}
            onValueChange={(next) => {
              if (form) form.correspondent_scopes = next;
            }}
            disabled={locked('correspondent_scopes')}
            badge={badge('correspondent_scopes')}
            hint={hint('correspondent_scopes')}
            error={errors.correspondent_scopes}
          />
        </section>

        {#if detail.options.answers_to}
          <section class="editor-section vstack" aria-labelledby="admin-user-answers-to">
            <h3 id="admin-user-answers-to" class="micro-label">Answers to</h3>
            <AnswersToFields
              value={form.answers_to ?? ''}
              room={form.answers_to_room ?? ''}
              stored={{
                value: detail.profile.answers_to ?? '',
                room: detail.profile.answers_to_room ?? '',
              }}
              choices={detail.options.answers_to}
              onChange={(value, room) => {
                if (!form) return;
                // An account with a user of its own has no use for the setting;
                // leaving that choice again brings back what is stored.
                if (form.send_from_own_address !== undefined && !locked('send_from_own_address')) {
                  if (!value) form.send_from_own_address = false;
                  else if (!form.answers_to && detail?.profile.answers_to)
                    form.send_from_own_address = detail.profile.send_from_own_address;
                }
                form.answers_to = value;
                form.answers_to_room = room;
              }}
              admin={alwaysDevelops}
              {waitsMinutes}
              badge={badge('answers_to')}
              hint={hint('answers_to')}
              locked={locked('answers_to') || locked('answers_to_room')}
              ownAddress={detail.options.own_address && form.send_from_own_address !== undefined
                ? {
                    ...detail.options.own_address,
                    name: form.full_name?.trim() || form.display_name.trim() || userId,
                    on: form.send_from_own_address,
                    stored: !!detail.profile.send_from_own_address,
                    onChange: (on) => {
                      if (form) form.send_from_own_address = on;
                    },
                    badge: badge('send_from_own_address'),
                    hint: hint('send_from_own_address'),
                    locked: locked('send_from_own_address'),
                  }
                : undefined}
              {errors}
            />
          </section>
        {/if}

        {#if showSms || showWhatsApp}
          <section class="editor-section vstack" aria-labelledby="admin-user-phone">
            <h3 id="admin-user-phone" class="micro-label">Phone</h3>
            {#if showSms}
              <Field
                label="SMS number"
                badge={badge('sms_phone_number')}
                hint={hint(
                  'sms_phone_number',
                  'Full international form, for example +48123456789.',
                )}
                error={errors.sms_phone_number ??
                  (smsInvalid ? 'Use the full international form, starting with +.' : undefined)}
              >
                <Input
                  bind:value={form.sms_phone_number}
                  type="tel"
                  autocomplete="off"
                  placeholder="+48123456789"
                  disabled={locked('sms_phone_number')}
                  invalid={smsInvalid || !!errors.sms_phone_number}
                />
              </Field>
              <ScopeWideningField
                label="Also available to text messages"
                subject="A text message"
                defaults={detail.options.weak_turn_options.defaults}
                risk="SMS cannot prove who sent a text, so whoever holds the number can ask for anything added here."
                value={form.weak_turn_scopes}
                options={weakTurnOptions}
                onValueChange={(next) => {
                  if (form) form.weak_turn_scopes = next;
                }}
                disabled={locked('weak_turn_scopes')}
                badge={badge('weak_turn_scopes')}
                hint={hint('weak_turn_scopes')}
                error={errors.weak_turn_scopes}
              />
            {/if}
            {#if showWhatsApp}
              <Field
                label="WhatsApp number"
                badge={badge('whatsapp_number')}
                hint={hint('whatsapp_number', 'Full international form, for example +48123456789.')}
                warning={whatsappHasIdentity && form.whatsapp_number !== detail.whatsapp.number
                  ? 'Changing the number discards the current enrollment, the open service window and any opt-out.'
                  : undefined}
                error={errors.whatsapp_number ??
                  (whatsappInvalid
                    ? 'Use the full international form, starting with +.'
                    : undefined)}
              >
                <div class="hstack">
                  <Input
                    bind:value={form.whatsapp_number}
                    type="tel"
                    aria-label="WhatsApp number"
                    autocomplete="off"
                    placeholder="+48123456789"
                    disabled={locked('whatsapp_number')}
                    invalid={whatsappInvalid || !!errors.whatsapp_number}
                  />
                  {#if showSms}
                    <Button
                      variant="secondary"
                      size="sm"
                      disabled={locked('whatsapp_number') || !form.sms_phone_number}
                      onclick={() => {
                        if (form) form.whatsapp_number = form.sms_phone_number;
                      }}>Same as SMS</Button
                    >
                  {/if}
                </div>
              </Field>
              <div class="hstack wrap">
                <Badge size="sm" variant={whatsappStatus.variant}>{whatsappStatus.label}</Badge>
                {#if detail.whatsapp.identity}
                  <span class="caption mono">{detail.whatsapp.identity}</span>
                {/if}
                {#if detail.whatsapp.last_seen_at}
                  <span class="caption"
                    >Last seen <Timestamp
                      value={detail.whatsapp.last_seen_at}
                      format="relative"
                    /></span
                  >
                {/if}
                {#if whatsappHasIdentity}
                  <Button variant="secondary" size="sm" onclick={() => (confirmReset = true)}
                    >Reset identity</Button
                  >
                {/if}
              </div>
            {/if}
          </section>
        {/if}

        <section class="editor-section vstack" aria-labelledby="admin-user-access">
          <h3 id="admin-user-access" class="micro-label">Access and limits</h3>
          {#if showDevelop}
            <Field
              label="Let the bot write code for this user"
              checkbox
              description={alwaysDevelops
                ? 'Always on for an admin.'
                : 'The bot can keep repositories for them on this server, install packages and use the Git account they connect.'}
              warning={mayDevelop && !form.develop && !alwaysDevelops
                ? 'Saving this stops the tasks this user has running.'
                : undefined}
              error={errors.develop}
            >
              <Checkbox
                checked={form.develop || alwaysDevelops}
                disabled={alwaysDevelops}
                onchange={(on) => {
                  if (form) form.develop = on;
                }}
              />
            </Field>
          {/if}
          {#if detail.options.modules.length}
            <Field
              label="Disabled modules"
              badge={badge('disabled_modules')}
              hint={hint('disabled_modules', 'Modules are on by default. Pick one to turn it off.')}
              error={errors.disabled_modules}
            >
              <ToggleGroup
                type="multiple"
                label="Disabled modules"
                value={form.disabled_modules}
                disabled={locked('disabled_modules')}
                options={detail.options.modules.map((name) => ({ value: name, label: name }))}
                onValueChange={(next) => {
                  if (form) form.disabled_modules = next as string[];
                }}
              />
            </Field>
          {/if}
          {#if detail.options.skills.length}
            <Field
              label="Disabled skills"
              badge={badge('disabled_skills')}
              hint={hint('disabled_skills', 'Pick a skill to turn it off for this user.')}
              error={errors.disabled_skills}
            >
              <MultiSelect
                value={form.disabled_skills}
                options={detail.options.skills.map((name) => ({ value: name, label: name }))}
                onValueChange={(next) => {
                  if (form) form.disabled_skills = next;
                }}
                disabled={locked('disabled_skills')}
                placeholder="Search skills to turn off…"
                emptyLabel="All skills are on."
                ariaLabel="Disabled skills"
              />
            </Field>
          {/if}
          {#each WORKER_FIELDS as [field, label] (field)}
            <Field
              {label}
              badge={badge(field)}
              hint={hint(field, 'Leave empty for the deployment default.')}
              error={errors[field]}
            >
              <Input
                type="number"
                min="0"
                step="1"
                placeholder="Deployment default"
                value={form[field] || ''}
                disabled={locked(field)}
                invalid={!!errors[field]}
                oninput={(e) => {
                  const raw = (e.currentTarget as HTMLInputElement).value;
                  if (form)
                    form[field] = raw === '' ? 0 : Math.max(0, Math.trunc(Number(raw)) || 0);
                }}
              />
            </Field>
          {/each}
          <p class="caption">
            Members manage installation briefing delivery in Briefings, under All users.
          </p>
        </section>

        <section class="editor-section vstack" aria-labelledby="admin-user-channels">
          <h3 id="admin-user-channels" class="micro-label">Channels</h3>
          <dl class="kv">
            <dt class="muted">Log channel</dt>
            <dd class:mono={!!detail.channels.log_channel}>
              {detail.channels.log_channel || 'Not provisioned'}
            </dd>
            <dt class="muted">Alerts channel</dt>
            <dd class:mono={!!detail.channels.alerts_channel}>
              {detail.channels.alerts_channel || 'Not provisioned'}
            </dd>
          </dl>
        </section>
      </FormStack>
    </div>
  {/if}

  {#snippet footer()}
    <Button variant="secondary" onclick={requestClose} disabled={busy}>Cancel</Button>
    <Button variant="primary" onclick={save} loading={busy} disabled={!dirty || unfinished}
      >Save</Button
    >
  {/snippet}
</Modal>

<ConfirmDialog
  bind:open={confirmReset}
  title="Reset WhatsApp identity"
  message="Keeps the number. The next message from it enrolls again. Use this when the person moved the number to a new phone."
  confirmLabel="Reset identity"
  onConfirm={resetWhatsApp}
/>

{#if confirmingLogin}
  <StepUpDialog
    action="admin_identity_change"
    name={userId}
    onConfirm={saveLogin}
    onComplete={() => (confirmingLogin = false)}
    onCancel={() => (confirmingLogin = false)}
  />
{/if}

<ConfirmDialog
  bind:open={confirmDiscard}
  title="Discard changes"
  message={`Are you sure? Your unsaved changes to ${detail?.profile.display_name || userId} will be lost.`}
  confirmLabel="Discard"
  onConfirm={discard}
/>

<style>
  .editor,
  .login-fields {
    display: flex;
    flex-direction: column;
    gap: var(--space-4);
    min-width: 0;
    margin: 0;
    padding: 0;
    border: 0;
  }

  .editor-section + .editor-section {
    padding-top: var(--space-3);
    border-top: 1px solid var(--border-subtle);
  }

  .editor h3,
  .editor p {
    margin: 0;
  }

  .login-state {
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
    font-size: var(--text-sm);
  }
</style>
