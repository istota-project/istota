<script lang="ts">
  import { Field, Input } from '@minot/ui';
  import { cronWords } from '$lib/cronWords';

  let {
    value = $bindable(),
    label = 'Schedule',
    zone = '',
    error,
  }: {
    value: string;
    label?: string;
    /** Whose clock it is, said in the hint: "in your timezone". */
    zone?: string;
    error?: string;
  } = $props();

  const words = $derived(cronWords(value));
  const hint = $derived(
    words
      ? `${words}${zone ? `, ${zone}` : ''}. The fields are minute, hour, day, month and weekday.`
      : `A cron expression${zone ? ` ${zone}` : ''}, for example 0 7 * * 1-5 for weekdays at 07:00.`,
  );
</script>

<Field {label} {hint} {error}>
  <Input bind:value monospace autocomplete="off" invalid={!!error} />
</Field>
