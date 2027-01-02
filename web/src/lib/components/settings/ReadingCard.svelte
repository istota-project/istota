<script lang="ts">
  import { Card, Field, FormGrid, Select, type SelectOption } from '@minot/ui';
  import { AuthError, type ReadingPreferences } from '$lib/api';
  import ReadingBody from '$lib/components/reading/ReadingBody.svelte';
  import { changeReadingPreferences, reading } from '$lib/reading/preferences.svelte';
  import { getCurrentUser } from '$lib/userContext';

  const identity = getCurrentUser();

  const fonts: SelectOption[] = [
    { value: 'system', label: 'System (default)' },
    { value: 'serif', label: 'Serif' },
    { value: 'monospace', label: 'Monospace' },
  ];
  const sizes: SelectOption[] = [90, 100, 110, 120, 135, 150].map((percent) => ({
    value: String(percent),
    label: percent === 100 ? '100% (default)' : `${percent}%`,
  }));
  const spacings: SelectOption[] = [
    { value: 'tight', label: 'Tight' },
    { value: 'normal', label: 'Normal (default)' },
    { value: 'loose', label: 'Loose' },
  ];
  const widths: SelectOption[] = [
    { value: 'narrow', label: 'Narrow' },
    { value: 'normal', label: 'Normal (default)' },
    { value: 'wide', label: 'Wide' },
    { value: 'full', label: 'Full' },
  ];

  const sample =
    '<p>The ferry left at six, an hour late, with two cars and a dozen passengers on board. ' +
    'By the time it reached the island the lamps along the harbour were lit, and somebody was ' +
    'already calling out the names of the hotels.</p>' +
    '<p>Nobody had written down the address. It was on the second street, above a shop that ' +
    'sold rope and lamp oil.</p>';

  async function change(changes: Partial<ReadingPreferences>) {
    try {
      await changeReadingPreferences(changes);
    } catch (e) {
      if (e instanceof AuthError) identity.expireSession();
    }
  }
</script>

<Card title="Reading" description="Feeds and Briefings. Applied at once, on all your devices.">
  <div class="fields">
    <FormGrid min="14rem">
      <Field label="Font">
        <Select
          value={reading.current.font}
          options={fonts}
          ariaLabel="Font"
          fullWidth
          onValueChange={(v) => change({ font: v as ReadingPreferences['font'] })}
        />
      </Field>
      <Field label="Line spacing">
        <Select
          value={reading.current.spacing}
          options={spacings}
          ariaLabel="Line spacing"
          fullWidth
          onValueChange={(v) => change({ spacing: v as ReadingPreferences['spacing'] })}
        />
      </Field>
      <Field label="Size" description="On top of Text size.">
        <Select
          value={String(reading.current.size_percent)}
          options={sizes}
          ariaLabel="Size"
          fullWidth
          onValueChange={(v) =>
            change({ size_percent: Number(v) as ReadingPreferences['size_percent'] })}
        />
      </Field>
      <Field label="Column width" description="Posts only.">
        <Select
          value={reading.current.width}
          options={widths}
          ariaLabel="Column width"
          fullWidth
          onValueChange={(v) => change({ width: v as ReadingPreferences['width'] })}
        />
      </Field>
    </FormGrid>
  </div>
  <div class="sample" role="group" aria-label="Sample">
    <ReadingBody html={sample} />
  </div>
</Card>

<style>
  /* Two columns or one, never three and a lone fourth. */
  .fields {
    max-width: 40rem;
  }

  .sample {
    padding-top: var(--space-4);
    border-top: 1px solid var(--border-subtle);
    color: var(--text-reading);
  }
  .sample > :global(.reading-body) {
    /* design-lint-allow: a reading preference, set on the document root. */
    max-width: var(--reading-width, 40rem);
  }
</style>
