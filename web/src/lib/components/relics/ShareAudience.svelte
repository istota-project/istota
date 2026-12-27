<script lang="ts">
  /**
   * Who may open a shared relic: chosen members and groups of this server, and
   * anyone with the link. For those who were picked it also asks whether they
   * use the entries saved in the page, which a link never gives. The caller
   * holds the choices and shares nothing until its own button is pressed.
   */
  import { Checkbox, Field, MultiSelect, OptionCards, type SelectOption } from '@minot/ui';
  import type {
    RelicAudienceOption,
    RelicReader,
    RelicShareChoices,
    RelicShareState,
  } from '$lib/api';
  import { READER_MARKS, readerName } from './audience';

  interface Props {
    options: RelicShareState['options'];
    /** Who has access now. An entry that is no longer on offer may stay, or be taken out. */
    held: RelicReader[];
    /** `user:<id>` and `group:<id>`. */
    picks: string[];
    link: boolean;
    entries: RelicShareChoices['entries'];
    /** What the choice about the link means for the link there is. */
    linkNote: string;
  }

  let {
    options,
    held,
    picks = $bindable(),
    link = $bindable(),
    entries = $bindable(),
    linkNote,
  }: Props = $props();

  /** Two of one name are told apart by their ids, in the list and once picked. */
  function named(kind: RelicReader['kind'], offered: RelicAudienceOption[]): SelectOption[] {
    return offered.map(({ id, label }) => {
      const shared = offered.some((other) => other.id !== id && other.label === label);
      return {
        value: `${kind}:${id}`,
        label: readerName(kind, shared ? `${label}, ${id}` : label),
      };
    });
  }

  const choices = $derived.by(() => {
    const offered = [...named('user', options.users), ...named('group', options.groups)];
    const left = held
      .map(({ kind, id, label, state }) => ({
        value: `${kind}:${id}`,
        label: readerName(kind, label),
        description: READER_MARKS[state],
      }))
      .filter((option) => !offered.some((other) => other.value === option.value));
    return [...offered, ...left];
  });
  const withGroup = $derived(picks.some((pick) => pick.startsWith('group:')));
  const linkHelp = $derived(
    link && !picks.length ? `${linkNote} What you saved in the page is not shared.` : linkNote,
  );
</script>

<Field
  label="People and groups"
  description={withGroup ? 'People who join the group later can open it too.' : undefined}
>
  <MultiSelect
    bind:value={picks}
    options={choices}
    chips="below"
    placeholder="Search people and groups…"
  />
</Field>
<Field label="Anyone with the link" checkbox description={linkHelp}>
  <Checkbox bind:checked={link} />
</Field>
{#if picks.length}
  <Field label="What is saved in it">
    <OptionCards
      label="What is saved in it"
      bind:value={() => entries, (next) => (entries = next as typeof entries)}
      options={[
        {
          value: 'apart',
          title: 'Kept apart',
          description: 'Each person has their own entries. Yours are not shared.',
        },
        {
          value: 'together',
          title: 'Used together',
          description:
            'Everyone you picked sees and changes the same entries, also those you made already.',
        },
      ]}
    />
  </Field>
{/if}
