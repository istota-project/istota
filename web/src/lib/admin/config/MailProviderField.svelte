<script lang="ts">
  import { onDestroy } from 'svelte';
  import {
    getAdminMailDomain,
    type AdminConfigField,
    type ConfigOp,
    type MailProvider,
  } from '$lib/api';
  import { Button } from '@minot/ui';
  import MailDomainNotes from '$lib/components/mail/MailDomainNotes.svelte';
  import MailProviderSteps from '$lib/components/mail/MailProviderSteps.svelte';
  import { createMailDomain } from '$lib/mail/mailDomain.svelte';
  import { findProvider } from '$lib/mail/mailProviders';
  import { displayValue, opFor, pathKey, type ConfigDraft } from './changeSet';
  import FieldControl from './FieldControl.svelte';
  import { choiceOps, undoChoiceOps } from './mailProvider';

  interface Props {
    field: AdminConfigField;
    /** Every field of `[email]`, whatever the page's filter shows. */
    fields: AdminConfigField[];
    ops: ConfigDraft['ops'];
    providers: MailProvider[];
    botName: string;
    editable: boolean;
    problem?: string;
    onOp: (op: ConfigOp | null, path: string[]) => void;
  }

  let { field, fields, ops, providers, botName, editable, problem, onOp }: Props = $props();

  function shown(name: string): string {
    const found = fields.find((f) => f.key === `email.${name}`);
    return found ? String(displayValue(found, ops[pathKey(found.path)]) ?? '') : '';
  }

  const provider = $derived(shown('provider'));
  const record = $derived(findProvider(providers, provider));
  const address = $derived(shown('bot_email').trim());
  /** Drawn as a choice here; the server leaves the vocabulary open, since a
   *  later release may have written another id. */
  const asChoice = $derived<AdminConfigField>({
    ...field,
    editor: field.editor === 'readonly' ? 'readonly' : 'choice',
    choices: [...providers.map((p) => p.id), ...(provider && !record ? [provider] : [])],
  });
  const labels = $derived(Object.fromEntries(providers.map((p) => [p.id, p.name])));
  let stepsOpen = $state(false);

  const mailDomain = createMailDomain(getAdminMailDomain);
  onDestroy(() => mailDomain.dispose());

  function check() {
    void mailDomain.check(provider, address);
  }

  function choose(op: ConfigOp | null, path: string[]) {
    const previous = provider;
    const others =
      op === null
        ? undoChoiceOps(providers, fields, ops, previous)
        : choiceOps(providers, fields, ops, previous, op.op === 'set' ? String(op.value) : '');
    onOp(op, path);
    for (const other of others) onOp(other.op, other.path);
    stepsOpen = op !== null;
    mailDomain.clear();
    if (op !== null) check();
  }

  /** The suggested address is the mailbox's too, unless it has another login. */
  function useAddress(suggested: string) {
    for (const name of ['bot_email', 'imap_user']) {
      const target = fields.find((f) => f.key === `email.${name}`);
      if (!target || target.editor === 'readonly') continue;
      if (name === 'bot_email' || !shown(name)) onOp(opFor(target, suggested), target.path);
    }
  }
</script>

<!--
  `[email] provider` on the Configuration page: the list, what the provider
  needs set up, and what DNS says about the bot's domain. Picking one fills in
  the servers in the fields below as pending changes.
-->
<FieldControl
  field={asChoice}
  op={ops[pathKey(field.path)]}
  {editable}
  {problem}
  choiceLabels={labels}
  onOp={choose}
  onSecret={() => {}}
>
  <div class="vstack" style:--vstack-gap="var(--space-2)">
    {#if record}
      <MailProviderSteps provider={record} {botName} bind:open={stepsOpen} />
    {/if}
    <MailDomainNotes
      domain={mailDomain}
      {address}
      {botName}
      providerName={record?.name ?? 'the provider'}
      onUse={editable ? useAddress : undefined}
      onCheck={check}
    />
    {#if !mailDomain.answer && !mailDomain.checking && !mailDomain.failed}
      <div>
        <Button variant="secondary" size="sm" onclick={check}
          >{address ? 'Check the mail domain' : 'Suggest an address'}</Button
        >
      </div>
    {/if}
  </div>
</FieldControl>
