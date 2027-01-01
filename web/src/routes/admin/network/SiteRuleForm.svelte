<script lang="ts">
  import { untrack } from 'svelte';
  import {
    AuthError,
    GroupApiError,
    addSiteRule,
    type NetworkPerson,
    type SiteRuleKind,
  } from '$lib/api';
  import {
    EVERYONE,
    RULE,
    added,
    effectOf,
    noteReaders,
    type SiteRuleDraft,
  } from '$lib/admin/sites';
  import { getCurrentUser } from '$lib/userContext';
  import { Field, FormModal, FormStack, Input, Select, ToggleGroup } from '@minot/ui';
  import { notifySuccess } from '@minot/ui/stores/notices';

  /** What the server keeps of a note. */
  const NOTE_MAX = 300;

  let {
    open = $bindable(false),
    draft,
    users,
    onchanged,
    oncancel,
  }: {
    open?: boolean;
    /** Read once: key the form to start over. A host given here cannot be changed. */
    draft: SiteRuleDraft;
    users: NetworkPerson[];
    /** The rule was added, or the page is out of date. */
    onchanged: () => void;
    oncancel: () => void;
  } = $props();

  const identity = getCurrentUser();

  const start = untrack(() => draft);
  let host = $state(start.host);
  let rule = $state<SiteRuleKind>(start.rule);
  let userId = $state(start.user_id);
  let note = $state('');
  let hostError = $state('');

  const user = $derived(
    userId
      ? (users.find((u) => u.user_id === userId) ?? { user_id: userId, display_name: userId })
      : null,
  );

  async function submit() {
    hostError = '';
    const site = host.trim();
    try {
      await addSiteRule({ host: site, rule, user_id: userId, note: note.trim() });
    } catch (e) {
      if (e instanceof AuthError) {
        identity.expireSession();
        return false;
      }
      if (!(e instanceof GroupApiError)) throw e;
      if (e.field === 'host') {
        hostError = e.message;
        return false;
      }
      if (e.status !== 404 && e.status !== 409) throw e;
      onchanged();
      // Only the user can be missing, and the server does not say so.
      throw e.status === 404 ? new Error('This user no longer exists.') : e;
    }
    notifySuccess(added(site, rule, user));
    onchanged();
  }
</script>

<FormModal
  bind:open
  title={start.host ? `${RULE[rule].label} site` : 'Add site'}
  description={effectOf(rule, user)}
  submitLabel={RULE[rule].label}
  busyLabel={rule === 'allow' ? 'Allowing…' : 'Blocking…'}
  canSubmit={host.trim() !== ''}
  onSubmit={submit}
  onCancel={oncancel}
>
  <FormStack>
    <Field
      label="Site"
      error={hostError}
      description={start.host ? undefined : 'The exact name, with no https:// in front.'}
    >
      {#if start.host}
        <span class="title-card host">{start.host}</span>
      {:else}
        <Input
          bind:value={host}
          oninput={() => (hostError = '')}
          invalid={!!hostError}
          monospace
          autocomplete="off"
          autocapitalize="none"
          spellcheck={false}
          placeholder="www.example.com"
        />
      {/if}
    </Field>
    <Field label="Rule">
      <ToggleGroup
        label="Rule"
        size="md"
        bind:value={() => rule, (next) => (rule = next as SiteRuleKind)}
        onValueChange={() => (hostError = '')}
        options={[
          { value: 'allow', label: RULE.allow.label },
          { value: 'block', label: RULE.block.label },
        ]}
      />
    </Field>
    <Field label="For">
      <Select
        bind:value={userId}
        fullWidth
        options={[
          { value: '', label: EVERYONE },
          ...users.map((u) => ({ value: u.user_id, label: u.display_name })),
        ]}
      />
    </Field>
    <Field label="Note" optional wide description={noteReaders(rule, user)}>
      <Input bind:value={note} autocomplete="off" maxlength={NOTE_MAX} />
    </Field>
  </FormStack>
</FormModal>

<style>
  .host {
    overflow-wrap: anywhere;
  }
</style>
