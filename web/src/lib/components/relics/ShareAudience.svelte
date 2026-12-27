<script lang="ts">
  /**
   * Who may open a shared relic: chosen members and groups of this server, and
   * anyone with the link. The caller holds both and shares nothing until its
   * own button is pressed.
   */
  import { Checkbox, Field, MultiSelect, type SelectOption } from '@minot/ui';
  import type { RelicAudienceOption, RelicReader, RelicShareState } from '$lib/api';
  import { READER_MARKS, readerName } from './audience';

  interface Props {
    options: RelicShareState['options'];
    /** Who has access now. An entry that is no longer on offer may stay, or be taken out. */
    held: RelicReader[];
    /** `user:<id>` and `group:<id>`. */
    picks: string[];
    link: boolean;
    /** What the choice about the link means for the link there is. */
    linkNote: string;
  }

  let { options, held, picks = $bindable(), link = $bindable(), linkNote }: Props = $props();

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
<Field label="Anyone with the link" checkbox description={linkNote}>
  <Checkbox bind:checked={link} />
</Field>
