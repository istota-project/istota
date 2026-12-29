<script lang="ts">
  import { createMailAlias, type MailAlias } from '$lib/api';
  import { Checkbox, Field, FormModal, FormStack, Input } from '@minot/ui';
  import { failureMessage } from '@minot/ui/ui/failure';

  let {
    onMade,
    onCancel,
  }: {
    /** The new address, for the caller to show. */
    onMade: (alias: MailAlias) => void;
    onCancel: () => void;
  } = $props();

  let open = $state(true);
  let label = $state('');
  let notify = $state(true);
  let labelError = $state('');

  async function save() {
    labelError = '';
    try {
      onMade((await createMailAlias({ label: label.trim(), notify })).alias);
    } catch (e) {
      if ((e as { field?: string | null }).field !== 'label') throw e;
      labelError = failureMessage(e);
      return false;
    }
  }
</script>

<FormModal
  bind:open
  title="New alias"
  submitLabel="Create"
  busyLabel="Creating…"
  canSubmit={label.trim() !== ''}
  onSubmit={save}
  {onCancel}
>
  <FormStack>
    <Field
      label="What is it for?"
      error={labelError}
      description="Only you see this. The address itself is random and does not say whose it is."
    >
      <Input bind:value={label} autocomplete="off" maxlength={200} placeholder="Corner shop" />
    </Field>
    <Checkbox
      bind:checked={notify}
      label="Tell me when mail arrives"
      description="Off, mail to the address is counted and thrown away. You cannot read it later."
    />
  </FormStack>
</FormModal>
