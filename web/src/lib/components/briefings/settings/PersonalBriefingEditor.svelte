<script lang="ts">
  import {
    upsertBriefing,
    type BriefingBlock,
    type BriefingBlockTemplate,
    type BriefingRoomOption,
    type EmailAccount,
    type UserBriefingRow,
  } from '$lib/api';
  import { Alert, Field, FormModal, FormStack, Input, type SelectOption } from '@minot/ui';
  import { notifyError, notifySuccess } from '@minot/ui/stores/notices';
  import { briefingsRefreshNonce } from '$lib/stores/briefings';
  import { firstOutput } from '$lib/deliveryDescriptor';
  import { DeliveryFields } from '$lib/components/settings';
  import BlockBuilder from '../BlockBuilder.svelte';
  import CronField from './CronField.svelte';
  import ScheduleCard from './ScheduleCard.svelte';
  import { channelLabel, derivedTitle } from './briefingSettings';

  let {
    name,
    schedule,
    blocks,
    templates,
    sourceKinds,
    browseOptions,
    rssOptions,
    sharedBlockOptions,
    feedsAvailable,
    feedsFailed = false,
    emailAccounts = [],
    newsletterAddresses,
    outputs,
    rooms,
    editBlockId = null,
    onSaved,
    onBlocksChange,
  }: {
    name: string;
    schedule: UserBriefingRow | undefined;
    blocks: BriefingBlock[];
    templates: BriefingBlockTemplate[];
    sourceKinds: string[];
    browseOptions: SelectOption[];
    rssOptions: SelectOption[];
    sharedBlockOptions: SelectOption[];
    feedsAvailable: boolean;
    feedsFailed?: boolean;
    emailAccounts?: EmailAccount[];
    newsletterAddresses?: string[];
    outputs: string[];
    rooms: BriefingRoomOption[];
    editBlockId?: number | null;
    onSaved: () => Promise<void>;
    onBlocksChange: (name: string, blocks: BriefingBlock[]) => void;
  } = $props();

  type Draft = {
    title: string;
    cron: string;
    output: string;
    conversation_token: string;
    enabled: boolean;
  };
  const fromSchedule = (row: UserBriefingRow | undefined): Draft => ({
    title: row?.title ?? '',
    cron: row?.cron ?? '0 7 * * *',
    output: row?.output ?? firstOutput(outputs),
    conversation_token: row?.conversation_token ?? '',
    enabled: row?.enabled ?? false,
  });
  const current = $derived(fromSchedule(schedule));
  let draft = $state<Draft>(fromSchedule(undefined));
  let editing = $state(false);
  let switching = $state(false);
  const held = $derived(!!schedule?.held);

  const roomName = $derived(
    rooms.find((r) => r.token === current.conversation_token)?.name ?? current.conversation_token,
  );
  const cronError = $derived(draft.cron.trim() ? '' : 'Choose a schedule.');
  const roomError = $derived(
    draft.output === 'talk' && !draft.conversation_token ? 'Choose a Talk room.' : '',
  );

  function openForm() {
    draft = { ...current };
    editing = true;
  }

  async function write(next: Draft) {
    await upsertBriefing({
      name,
      title: next.title.trim(),
      cron: next.cron.trim(),
      output: next.output,
      // An output set elsewhere, `talk,email` say, has no room picker here; its
      // stored room goes back with it, or the server refuses the save.
      conversation_token:
        next.output === 'talk' || next.output === schedule?.output
          ? next.conversation_token
          : undefined,
      enabled: next.enabled,
    });
    briefingsRefreshNonce.update((n) => n + 1);
  }

  // The save landed whatever the reload after it does, so the reload's failure
  // is not the dialog's to report as an unsaved form.
  async function reload() {
    try {
      await onSaved();
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Saved, but the page could not be refreshed.');
    }
  }

  async function save() {
    await write(draft);
    await reload();
    notifySuccess('Schedule and delivery saved');
  }

  async function toggle() {
    switching = true;
    try {
      await write({ ...current, enabled: !current.enabled });
      await reload();
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Could not save the schedule.');
    } finally {
      switching = false;
    }
  }
</script>

{#snippet alerts()}
  {#if schedule?.room_refused}
    <Alert title="You are not in this briefing's room" variant="warn">
      This briefing will not run until you choose another destination or join the room again.
    </Alert>
  {/if}
{/snippet}

{#snippet facts()}
  <dt>Delivery</dt>
  <dd>
    {channelLabel(current.output)}{#if current.output === 'talk' && roomName}, {roomName}{/if}
  </dd>
  <dt>Title</dt>
  <dd>{current.title || derivedTitle(name)}</dd>
{/snippet}

<ScheduleCard
  cron={current.cron}
  enabled={current.enabled}
  {held}
  {switching}
  switchable={!!schedule}
  {alerts}
  {facts}
  onToggle={() => void toggle()}
  onEdit={openForm}
/>

{#key name}
  <BlockBuilder
    description="Ordered blocks, each gathered from its sources and summarized or shown as is. Changes save as you make them."
    briefingName={name}
    {editBlockId}
    {blocks}
    {templates}
    {sourceKinds}
    {browseOptions}
    {rssOptions}
    {sharedBlockOptions}
    {feedsAvailable}
    {feedsFailed}
    {emailAccounts}
    {newsletterAddresses}
    onChange={onBlocksChange}
  />
{/key}

{#if editing}
  <FormModal
    bind:open={editing}
    title="Edit schedule and delivery"
    width="480px"
    canSubmit={!cronError && !roomError}
    onSubmit={save}
    onCancel={() => (editing = false)}
  >
    <FormStack>
      <Field
        label="Title"
        hint="Shown on every edition, followed by its date. Leave blank to use the name."
      >
        <Input bind:value={draft.title} placeholder={derivedTitle(name)} />
      </Field>
      <CronField bind:value={draft.cron} zone="in your timezone" error={cronError} />
      <DeliveryFields
        {outputs}
        talkRooms={rooms}
        output={draft.output}
        room={draft.conversation_token}
        {roomError}
        onOutputChange={(v) => (draft.output = v)}
        onRoomChange={(v) => (draft.conversation_token = v)}
      />
    </FormStack>
  </FormModal>
{/if}
