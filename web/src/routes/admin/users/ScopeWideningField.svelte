<script lang="ts">
  import { Field, MultiSelect, type SelectOption } from '@minot/ui';

  /**
   * A scope widening for a turn that reaches less than a member's own: mail
   * someone else wrote, a text message. The defaults are named in the
   * description, never offered; `options` is what the server says may be added,
   * and a stored name it no longer offers stays a removable chip.
   */
  interface Props {
    label: string;
    /** Who the setting widens for, leading the description. */
    subject: string;
    /** Empty when the server could not read the skill index: then only `risk` shows. */
    defaults: string[];
    /** What adding a scope risks, after the defaults. */
    risk: string;
    value: string[];
    options: SelectOption[];
    onValueChange: (next: string[]) => void;
    disabled?: boolean;
    badge?: string;
    hint?: string;
    error?: string;
  }

  let {
    label,
    subject,
    defaults,
    risk,
    value,
    options,
    onValueChange,
    disabled = false,
    badge,
    hint,
    error,
  }: Props = $props();
</script>

<Field
  {label}
  {badge}
  {hint}
  description={defaults.length ? `${subject} can use only ${defaults.join(', ')}. ${risk}` : risk}
  {error}
>
  <MultiSelect
    {value}
    {options}
    {onValueChange}
    {disabled}
    placeholder="Search skills to add…"
    emptyLabel="Nothing added."
    ariaLabel={label}
  />
</Field>
