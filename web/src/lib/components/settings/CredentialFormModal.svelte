<script lang="ts">
  import { onDestroy, untrack } from 'svelte';
  import {
    AuthError,
    CredentialWriteError,
    createCredential,
    updateLocalCredential,
    type CredentialSummary,
  } from '$lib/api';
  import { Field, FormModal, FormStack, Input, Checkbox, SecretField, Disclosure } from '@minot/ui';
  import { notifySuccess } from '@minot/ui/stores/notices';
  import CredentialAccessFields from './CredentialAccessFields.svelte';

  /**
   * Add a credential, or edit one added in Istota.
   *
   * Mounted for one open and unmounted on close, so every field starts from
   * the props and the value never outlives the dialog. The value is held in
   * this component's own state and nowhere else: not a store, not storage,
   * not a URL and not a notice.
   */
  interface Props {
    mode: 'add' | 'edit';
    /** The credential being edited. Ignored on add. */
    credential?: CredentialSummary | null;
    rooms: { token: string; name: string }[];
    /** With the broker off a task can read any credential, so a site stays optional. */
    brokerEnabled?: boolean;
    onClose: () => void;
    onSaved: (name: string) => void;
    onSignedOut?: () => void;
  }

  let {
    mode,
    credential = null,
    rooms,
    brokerEnabled = true,
    onClose,
    onSaved,
    onSignedOut = () => {},
  }: Props = $props();

  // Read once: the form is mounted per open, and a list refresh behind it must
  // not rewrite what the user is typing.
  const start = untrack(() => (mode === 'edit' ? credential : null));
  const editing = start !== null;
  const initialUrl = start?.url ?? '';
  // From the server, which splits the bound hosts with the parser that bound
  // them; a string comparison here would read `host:443` as an extra host and
  // keep it bound after the site changed.
  const initialExtraHosts = start?.extra_hosts ?? '';

  let open = $state(true);
  let busy = $state(false);
  let errors: Record<string, string> = $state({});

  let name = $state(editing ? (start?.name ?? '') : '');
  let value = $state('');
  let username = $state('');
  let removeUsername = $state(false);
  let otp = $state('');
  let removeOtp = $state(false);
  let site = $state(initialUrl);
  let extraHosts = $state(initialExtraHosts);
  let headers = $state(editing ? (start?.headers ?? []).join(', ') : '');
  let revealable = $state(editing ? (start?.revealable ?? false) : false);
  let moreOpen = $state(false);

  let scope = $state<'all' | 'rooms'>('all');
  let selectedRooms: string[] = $state([]);
  let scheduled = $state(false);
  let allowHttp = $state(false);

  const usernameSet = editing && (start?.username_set ?? false);
  // Access binds to a host, and either field gives one.
  let hasHost = $derived(site.trim() !== '' || extraHosts.trim() !== '');
  // Without a host nothing can be granted, so only a readable secret is of use.
  let siteRequired = $derived(brokerEnabled && !revealable && extraHosts.trim() === '');
  let shownFields = $derived(
    new Set(
      ['name', 'value', 'username', 'otp', 'url', 'extra_hosts', 'headers'].concat(
        !editing && hasHost ? ['access'] : [],
      ),
    ),
  );

  function clearSecret() {
    value = '';
    username = '';
    otp = '';
  }

  onDestroy(clearSecret);

  function cancel() {
    clearSecret();
    onClose();
  }

  async function save() {
    errors = {};
    // The dialog form is `novalidate`, so `required` on the field stops nothing.
    if (siteRequired && site.trim() === '') {
      errors = {
        url: 'Enter a site, or turn on "Tasks may read the secret". Without either, no task can use it.',
      };
      moreOpen = true;
      return false;
    }
    busy = true;
    try {
      if (editing) {
        await updateLocalCredential(name, {
          value: value === '' ? null : value,
          username: removeUsername ? '' : username === '' ? null : username,
          ...(removeOtp ? { otp: '' } : otp !== '' ? { otp } : {}),
          url: site,
          extra_hosts: extraHosts,
          headers,
          revealable,
        });
      } else {
        await createCredential({
          name,
          value,
          username,
          ...(otp !== '' ? { otp } : {}),
          url: site,
          extra_hosts: extraHosts,
          headers,
          revealable,
          ...(hasHost
            ? {
                access: {
                  scope_mode: scope,
                  rooms: scope === 'rooms' ? selectedRooms : [],
                  allow_scheduled: scheduled,
                  allow_http: allowHttp,
                },
              }
            : {}),
        });
      }
      const saved = name;
      clearSecret();
      notifySuccess(editing ? `Saved ${saved}` : `Added ${saved}`);
      onSaved(saved);
      onClose();
    } catch (e) {
      if (e instanceof AuthError) {
        clearSecret();
        onSignedOut();
        return false;
      }
      if (e instanceof CredentialWriteError && e.field && shownFields.has(e.field)) {
        errors = { [e.field]: e.message };
        if (e.field === 'extra_hosts' || e.field === 'headers') moreOpen = true;
        return false;
      }
      throw new Error((e as Error).message || 'The credential could not be saved.');
    } finally {
      busy = false;
    }
  }
</script>

<FormModal
  bind:open
  title={editing ? `Edit ${name}` : 'Add credential'}
  width="480px"
  submitLabel={editing ? 'Save' : 'Add credential'}
  onSubmit={save}
  onCancel={cancel}
>
  <FormStack disabled={busy}>
    <div class="cred-field">
      <Field label="Name" error={errors.name}>
        <Input
          bind:value={name}
          readonly={editing}
          required={!editing}
          monospace
          autocomplete="off"
          spellcheck="false"
          invalid={!!errors.name}
        />
      </Field>
      {#if !editing}
        <p class="caption">Lowercase letters, digits and underscores. Tasks use this name.</p>
      {/if}
    </div>
    <div class="cred-field">
      <SecretField
        label="Secret"
        configured={editing}
        required={!editing}
        {value}
        error={errors.value}
        onValueChange={(next) => (value = next)}
      />
      {#if editing}<p class="caption">Leave empty to keep the current secret.</p>{/if}
    </div>
    <div class="cred-field">
      <Field label="Username (optional)" error={errors.username}>
        <Input
          bind:value={username}
          autocomplete="off"
          disabled={removeUsername}
          invalid={!!errors.username}
        />
      </Field>
      {#if usernameSet}
        <p class="caption">Leave empty to keep it.</p>
        <Field label="Remove username" checkbox>
          <Checkbox bind:checked={removeUsername} />
        </Field>
      {/if}
    </div>
    <div class="cred-field">
      <Field label="Two-factor (TOTP, optional)" error={errors.otp}>
        <Input
          type="password"
          bind:value={otp}
          placeholder="otpauth://totp/... or base32 secret"
          autocomplete="off"
          spellcheck="false"
          disabled={removeOtp}
          invalid={!!errors.otp}
        />
      </Field>
      {#if editing && start?.otp_set}
        <p class="caption">Leave empty to keep two-factor.</p>
        <Field label="Remove two-factor" checkbox>
          <Checkbox bind:checked={removeOtp} />
        </Field>
      {/if}
    </div>
    <div class="cred-field">
      <Field label={siteRequired ? 'Site' : 'Site (optional)'} error={errors.url}>
        <Input
          bind:value={site}
          required={siteRequired}
          placeholder="api.example.com"
          autocomplete="off"
          spellcheck="false"
          invalid={!!errors.url}
        />
      </Field>
      <p class="caption">The credential is only ever sent here.</p>
    </div>
    {#if !editing}
      <div class="cred-field" data-testid="credential-access">
        <p class="micro-label">Who may use it</p>
        {#if hasHost}
          <CredentialAccessFields
            {rooms}
            bind:scope
            bind:selected={selectedRooms}
            bind:scheduled
            bind:allowHttp
            error={errors.access}
          />
        {:else if revealable}
          <p class="caption">
            Without a site there is no access to choose. Your tasks can read the secret in any room.
          </p>
        {:else}
          <p class="caption">Add a site to choose who may use it.</p>
        {/if}
      </div>
    {/if}
    <Disclosure summary="More options" bind:open={moreOpen}>
      <div class="cred-more-fields">
        <div class="cred-field">
          <Field label="Also used on" error={errors.extra_hosts}>
            <Input
              bind:value={extraHosts}
              placeholder="api2.example.com, example.org"
              autocomplete="off"
              spellcheck="false"
              invalid={!!errors.extra_hosts}
            />
          </Field>
          <p class="caption">Other hosts it may be sent to, separated by commas.</p>
        </div>
        <div class="cred-field">
          <Field label="Headers" error={errors.headers}>
            <Input
              bind:value={headers}
              autocomplete="off"
              spellcheck="false"
              invalid={!!errors.headers}
            />
          </Field>
          <p class="caption">
            Request headers it may be sent in, separated by commas. Leave empty for the usual
            authorization headers.
          </p>
        </div>
        <div class="cred-field">
          <Field label="Tasks may read the secret" checkbox>
            <Checkbox bind:checked={revealable} />
          </Field>
          <p class="caption">Otherwise a task can only have Istota send it.</p>
        </div>
      </div>
    </Disclosure>
  </FormStack>
</FormModal>

<style>
  .cred-field {
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
  }

  .cred-field .caption,
  .cred-field .micro-label {
    margin: 0;
  }

  .cred-more-fields {
    display: flex;
    flex-direction: column;
    gap: var(--space-3);
  }
</style>
