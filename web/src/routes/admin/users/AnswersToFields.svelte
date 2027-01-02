<script lang="ts">
  import { Alert, Checkbox, Field, Select, type SelectOption } from '@minot/ui';
  import type { AnswersToChoices } from '$lib/api';
  import {
    answersToKind,
    answersToRoom,
    showsOwnAddress,
    timeoutText,
    type AnswersToKind,
  } from './answersTo';

  /**
   * Who receives an account's notices, and may answer for it, where nobody
   * signs in to it. `answers_to` and `answers_to_room` are one choice: the room
   * is one of the group's own, so changing the group takes the room with it.
   * Sending from the account's own address belongs to the same choice.
   */
  interface Props {
    /** `''`, `user:<id>` or `group:<id>`; the part after the colon is empty until one is picked. */
    value: string;
    room: string;
    stored: { value: string; room: string };
    choices: AnswersToChoices;
    onChange: (value: string, room: string) => void;
    /** An admin account always answers for itself. */
    admin: boolean;
    /** A stranger's mail to the account waits for approval, this many minutes. */
    waitsMinutes: number | null;
    badge?: string;
    hint?: string;
    locked: boolean;
    /** Absent on a backend that predates the setting. */
    ownAddress?: {
      on: boolean;
      stored: boolean;
      address: string | null;
      problem: string;
      /** The name others see, as the form holds it now. */
      name: string;
      onChange: (on: boolean) => void;
      badge?: string;
      hint?: string;
      locked: boolean;
    };
    errors: { answers_to?: string; answers_to_room?: string; send_from_own_address?: string };
  }

  let {
    value,
    room,
    stored,
    choices,
    onChange,
    admin,
    waitsMinutes,
    badge,
    hint,
    locked,
    ownAddress,
    errors,
  }: Props = $props();

  // bits-ui's "nothing picked" is `''`, so the bell alone gets a key of its own.
  const NO_ROOM = 'none';

  const kind = $derived<AnswersToKind>(admin ? 'self' : answersToKind(value));
  const picked = $derived(value.slice(value.indexOf(':') + 1));

  const kindOptions = $derived<SelectOption[]>([
    { value: 'self', label: 'Its own user' },
    {
      value: 'user',
      label: 'A person',
      disabled: !choices.users.length,
      description: choices.users.length ? undefined : 'There is nobody to choose.',
    },
    {
      value: 'group',
      label: 'A group',
      disabled: !choices.groups.length,
      description: choices.groups.length ? undefined : 'There is no group to choose.',
    },
  ]);
  const people = $derived(
    kind === 'group'
      ? choices.groups.map((g) => ({ value: g.group_id, label: g.display_name }))
      : choices.users.map((u) => ({ value: u.user_id, label: u.display_name })),
  );
  // What is stored stays visible after it stops being on offer.
  const missing = $derived(picked !== '' && !people.some((p) => p.value === picked));
  const peopleOptions = $derived(missing ? [{ value: picked, label: picked }, ...people] : people);
  const rooms = $derived(choices.groups.find((g) => g.group_id === picked)?.rooms ?? []);
  const roomMissing = $derived(room !== '' && !rooms.some((r) => r.token === room));
  const roomOptions = $derived<SelectOption[]>([
    { value: NO_ROOM, label: 'Notifications only' },
    ...(roomMissing ? [{ value: room, label: 'Unavailable room' }] : []),
    ...rooms.map((r) => ({ value: r.token, label: r.name || 'Room' })),
  ]);

  const showOwnAddress = $derived(
    showsOwnAddress(value, { value: stored.value, on: ownAddress?.stored }, admin),
  );
  const noEffect = $derived(
    kind === 'self' ? 'the account has a user of its own' : (ownAddress?.problem ?? ''),
  );

  function pickKind(next: string) {
    if (next === answersToKind(stored.value)) onChange(stored.value, stored.room);
    else onChange(next === 'self' ? '' : `${next}:`, '');
  }
</script>

<Field
  label="Notices and questions go to"
  {badge}
  {hint}
  description={admin
    ? 'An admin account always answers for itself.'
    : 'For a mailbox nobody signs in to. Its notes, alerts and questions go to the people chosen here, and they can answer for it. List its public address under the account’s email addresses.'}
  error={kind === 'self' ? errors.answers_to : undefined}
>
  <Select
    value={kind}
    options={kindOptions}
    ariaLabel="Notices and questions go to"
    fullWidth
    disabled={locked || admin}
    onValueChange={pickKind}
  />
</Field>
{#if kind !== 'self'}
  <Field
    label={kind === 'group' ? 'Group' : 'Person'}
    warning={missing
      ? `This ${kind === 'group' ? 'group' : 'person'} is no longer available.`
      : undefined}
    error={errors.answers_to}
  >
    <Select
      value={picked}
      options={peopleOptions}
      placeholder={kind === 'group' ? 'Choose a group' : 'Choose a person'}
      ariaLabel={kind === 'group' ? 'Group' : 'Person'}
      fullWidth
      disabled={locked}
      onValueChange={(id) => {
        if (id !== picked) onChange(`${kind}:${id}`, answersToRoom(`${kind}:${id}`, stored));
      }}
    />
  </Field>
{/if}
{#if kind === 'group' && picked}
  <Field
    label="Post mail notes in"
    warning={roomMissing
      ? 'This room is no longer available. Mail notes go to notifications only.'
      : undefined}
    error={errors.answers_to_room}
  >
    <Select
      value={room || NO_ROOM}
      options={roomOptions}
      ariaLabel="Post mail notes in"
      fullWidth
      disabled={locked}
      onValueChange={(token) => onChange(value, token === NO_ROOM ? '' : token)}
    />
  </Field>
{/if}
{#if ownAddress && showOwnAddress}
  <Field
    label="Send mail from its own address"
    checkbox
    badge={ownAddress.badge}
    hint={ownAddress.hint}
    description={!noEffect
      ? `Others see ${ownAddress.name} <${ownAddress.address}>. Change the name under Full name.`
      : ownAddress.on
        ? undefined
        : `No effect: ${noEffect}.`}
    warning={noEffect && ownAddress.on ? `No effect: ${noEffect}.` : undefined}
    error={errors.send_from_own_address}
  >
    <Checkbox checked={ownAddress.on} disabled={ownAddress.locked} onchange={ownAddress.onChange} />
  </Field>
{/if}
{#if waitsMinutes !== null && kind !== 'self'}
  <Alert appearance="inline" variant="warn">
    New senders wait for approval and are dropped after {timeoutText(waitsMinutes)}. Turn on
    answering unknown senders for a public address.
  </Alert>
{/if}
