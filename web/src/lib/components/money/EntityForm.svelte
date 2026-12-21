<script lang="ts">
  import { onMount, untrack } from 'svelte';
  import {
    KEY_RE,
    KEY_HINT,
    getLedgers,
    getAccounts,
    type EntityRow,
    type EntityInput,
  } from '$lib/money/api';
  import {
    DEFAULT_EXEMPTION_BASIS,
    DEFAULT_VAT_ACCOUNT,
    JURISDICTION_OPTIONS,
    VAT_STATUS_OPTIONS,
    nipError,
  } from '$lib/money/vatOptions';
  import { numberPatternError } from '$lib/money/numberPattern';
  import {
    FormModal,
    FormGrid,
    FormStack,
    Select,
    Field,
    Checkbox,
    Input,
    TextArea,
  } from '@minot/ui';

  /**
   * Create/edit form for a billing entity.
   *
   * Invoice identity and payment detection settings share this form. The
   * delete guard behind it is strict: a client whose entity vanished falls
   * back to whichever company happens to be first, and the next invoice
   * carries a different legal entity's name, address and payment details.
   *
   * Optional fields clear with `""`, never `null` — the store skips null when
   * merging, so a null would leave the old value in place while the form
   * showed the field as cleared.
   *
   * The Polish tax fields show only for jurisdiction PL, but are always sent
   * as they stand, so switching the jurisdiction off and on loses nothing.
   */
  interface Props {
    entity?: EntityRow | null;
    onSave: (key: string, data: EntityInput) => void | Promise<void>;
    onCancel: () => void;
  }

  let { entity = null, onSave, onCancel }: Props = $props();

  // Holds the detection controls still while a save is out.
  let saving = $state(false);

  const isEdit = untrack(() => !!entity);

  let key = $state(untrack(() => entity?.key ?? ''));
  let name = $state(untrack(() => entity?.name ?? ''));
  let email = $state(untrack(() => entity?.email ?? ''));
  let address = $state(untrack(() => entity?.address ?? ''));
  let paymentInstructions = $state(untrack(() => entity?.payment_instructions ?? ''));
  let logo = $state(untrack(() => entity?.logo ?? ''));
  let arAccount = $state(untrack(() => entity?.ar_account ?? ''));
  let bankAccount = $state(untrack(() => entity?.bank_account ?? ''));
  let currency = $state(untrack(() => entity?.currency ?? ''));
  let detectionEnabled = $state(untrack(() => entity?.payment_detection_enabled ?? false));
  let detectionLedger = $state(untrack(() => entity?.payment_detection_ledger ?? ''));
  let incomeAccount = $state(untrack(() => entity?.payment_detection_income_account ?? ''));
  let jurisdiction = $state(untrack(() => entity?.jurisdiction ?? ''));
  let taxId = $state(untrack(() => entity?.tax_id ?? ''));
  let vatId = $state(untrack(() => entity?.vat_id ?? ''));
  let vatStatus = $state(untrack(() => entity?.vat_status ?? ''));
  let exemptionBasis = $state(untrack(() => entity?.exemption_basis ?? ''));
  let businessStart = $state(untrack(() => entity?.business_start ?? ''));
  let numberPattern = $state(untrack(() => entity?.number_pattern ?? ''));
  let bankIban = $state(untrack(() => entity?.bank_iban ?? ''));
  let bankSwift = $state(untrack(() => entity?.bank_swift ?? ''));
  let vatAccount = $state(untrack(() => entity?.vat_account ?? ''));
  let ledgers = $state<string[]>([]);
  let incomeAccounts = $state<string[]>([]);
  let ledgersLoading = $state(true);
  let accountsLoading = $state(false);
  let ledgerError = $state('');
  let accountError = $state('');
  let loadedLedger = $state('');
  let open = $state(true);

  onMount(() => {
    let active = true;
    async function loadLedgers() {
      try {
        const names = await getLedgers();
        if (!active) return;
        ledgers = names;
        // Older imported settings may use a different case than the registry.
        detectionLedger =
          names.find((name) => name.toLowerCase() === detectionLedger.toLowerCase()) ??
          detectionLedger;
      } catch (e) {
        if (active) ledgerError = e instanceof Error ? e.message : 'Failed to load ledgers';
      } finally {
        if (active) ledgersLoading = false;
      }
    }
    void loadLedgers();
    return () => {
      active = false;
    };
  });

  $effect(() => {
    const ledger = detectionLedger;
    let active = true;
    incomeAccounts = [];
    loadedLedger = '';
    accountError = '';
    accountsLoading = false;
    if (ledgersLoading || ledgerError || !ledgers.includes(ledger)) return;
    accountsLoading = true;
    async function loadAccounts() {
      try {
        const data = await getAccounts({ ledger });
        if (!active) return;
        incomeAccounts = data.accounts
          .map((row) => row.account)
          .filter((account) => account.startsWith('Income:'));
        loadedLedger = ledger;
        // Preserve a saved selection, including an unavailable one the user
        // must explicitly replace or disable.
        if (!incomeAccount && incomeAccounts.length === 1) incomeAccount = incomeAccounts[0];
      } catch (e) {
        if (active)
          accountError = e instanceof Error ? e.message : 'Failed to load income accounts';
      } finally {
        if (active) accountsLoading = false;
      }
    }
    void loadAccounts();
    return () => {
      active = false;
    };
  });

  function changeLedger(next: string) {
    if (next === detectionLedger) return;
    detectionLedger = next;
    incomeAccount = '';
  }

  const ledgerOptions = $derived([
    ...ledgers.map((name) => ({ value: name, label: name })),
    ...(detectionLedger && !ledgers.includes(detectionLedger)
      ? [{ value: detectionLedger, label: `${detectionLedger} (unavailable)`, disabled: true }]
      : []),
  ]);
  const incomeOptions = $derived([
    ...incomeAccounts.map((account) => ({ value: account, label: account })),
    ...(incomeAccount && !incomeAccounts.includes(incomeAccount)
      ? [{ value: incomeAccount, label: `${incomeAccount} (unavailable)`, disabled: true }]
      : []),
  ]);
  const ledgerProblem = $derived(
    ledgerError ||
      (ledgersLoading
        ? ''
        : !ledgers.length
          ? 'No ledgers configured.'
          : detectionLedger && !ledgers.includes(detectionLedger)
            ? 'Saved ledger is unavailable. Choose another ledger or turn detection off.'
            : ''),
  );
  const accountProblem = $derived(
    accountError ||
      (loadedLedger !== detectionLedger || !loadedLedger
        ? ''
        : !incomeAccounts.length
          ? 'No income accounts in this ledger.'
          : incomeAccount && !incomeAccounts.includes(incomeAccount)
            ? 'Saved income account is unavailable. Choose another account or turn detection off.'
            : ''),
  );
  const detectionReady = $derived(
    !ledgersLoading &&
      !accountsLoading &&
      !ledgerProblem &&
      !accountProblem &&
      !!detectionLedger &&
      loadedLedger === detectionLedger &&
      incomeAccounts.includes(incomeAccount),
  );

  const keyError = $derived(!isEdit && key && !KEY_RE.test(key) ? KEY_HINT : '');
  // The logo is base64-embedded into the invoice, resolved against the
  // accounting folder — an absolute path or a `..` climb would reach outside
  // it. Rejected server-side too; this puts the message on the field.
  const logoError = $derived.by(() => {
    const value = logo.trim().replace(/\\/g, '/');
    if (!value) return '';
    const escapes =
      value.startsWith('/') || value.startsWith('~') || /^[A-Za-z]:/.test(value)
        ? true
        : value.split('/').includes('..');
    return escapes ? 'Expected a path inside the accounting folder' : '';
  });
  const polish = $derived(jurisdiction === 'PL');
  const taxIdError = $derived(polish ? nipError(taxId) : '');
  const numberPatternProblem = $derived(numberPatternError(numberPattern));
  const canSave = $derived(
    !!name.trim() &&
      (isEdit || (!!key && !keyError)) &&
      !logoError &&
      !taxIdError &&
      !numberPatternProblem &&
      (!detectionEnabled || detectionReady),
  );

  async function handleSave() {
    saving = true;
    try {
      await onSave(isEdit ? (entity as EntityRow).key : key.trim(), {
        name: name.trim(),
        email: email.trim(),
        address,
        payment_instructions: paymentInstructions,
        logo: logo.trim(),
        ar_account: arAccount.trim(),
        bank_account: bankAccount.trim(),
        currency: currency.trim(),
        payment_detection_enabled: detectionEnabled,
        payment_detection_ledger: detectionLedger,
        payment_detection_income_account: incomeAccount,
        jurisdiction,
        tax_id: taxId.trim(),
        vat_id: vatId.trim(),
        vat_status: vatStatus,
        exemption_basis: exemptionBasis.trim(),
        business_start: businessStart,
        number_pattern: numberPattern.trim(),
        bank_iban: bankIban.trim(),
        bank_swift: bankSwift.trim(),
        vat_account: vatAccount.trim(),
      });
    } finally {
      saving = false;
    }
  }
</script>

<FormModal
  bind:open
  title={isEdit ? `Edit ${entity?.name || entity?.key}` : 'Add entity'}
  width="420px"
  canSubmit={canSave}
  onSubmit={handleSave}
  {onCancel}
>
  <div class="vstack" style:--vstack-gap="var(--space-2)">
    {#if isEdit}
      <Field label="Key" description="The key is the identity — clients reference it by name.">
        <code class="key-value">{entity?.key}</code>
      </Field>
    {:else}
      <Field label="Key" hint="Short identifier clients point at." error={keyError}>
        <Input type="text" bind:value={key} placeholder="main" autocomplete="off" />
      </Field>
    {/if}

    <Field label="Name" hint="Printed on the invoice.">
      <Input type="text" bind:value={name} placeholder="Acme Studio LLC" />
    </Field>

    <Field label="Email">
      <Input type="text" bind:value={email} placeholder="billing@example.com" />
    </Field>

    <Field label="Address" wide>
      <TextArea rows={3} bind:value={address} />
    </Field>

    <Field label="Payment instructions" wide hint="Printed at the foot of the invoice.">
      <TextArea rows={3} bind:value={paymentInstructions} />
    </Field>

    <Field
      label="Logo path"
      hint="Relative to your accounting folder, e.g. invoices/logo.png."
      error={logoError}
    >
      <Input type="text" bind:value={logo} placeholder="invoices/logo.png" />
    </Field>

    <Field label="A/R account">
      <Input type="text" bind:value={arAccount} placeholder="Assets:Accounts-Receivable" />
    </Field>

    <Field label="Bank account">
      <Input type="text" bind:value={bankAccount} placeholder="Assets:Bank:Checking" />
    </Field>

    <Field label="Currency">
      <Input type="text" bind:value={currency} placeholder="USD" />
    </Field>

    <!-- One row each: a 28-character IBAN does not fit half a modal. -->
    <Field label="IBAN" hint="Printed on the invoice beside the payment instructions.">
      <Input type="text" bind:value={bankIban} monospace autocomplete="off" />
    </Field>
    <Field label="SWIFT / BIC">
      <Input type="text" bind:value={bankSwift} monospace autocomplete="off" />
    </Field>

    <Field
      label="Invoice numbers"
      hint="A pattern with {'{seq}'} once, and optionally {'{yyyy}'} to restart each year (add {'{mm}'} to restart each month), e.g. FV/{'{seq}'}/{'{yyyy}'}. Blank keeps the shared INV-000001 sequence."
      error={numberPatternProblem}
    >
      <Input
        type="text"
        bind:value={numberPattern}
        placeholder="INV-000001"
        monospace
        autocomplete="off"
      />
    </Field>

    <Field
      label="Tax jurisdiction"
      hint="Where this entity is taxed. United States and None issue a plain invoice. Poland adds the tax IDs, VAT treatment and the annotations Polish law requires."
    >
      <Select
        bind:value={jurisdiction}
        options={JURISDICTION_OPTIONS}
        fullWidth
        ariaLabel="Tax jurisdiction"
      />
    </Field>

    {#if polish}
      <FormStack legend="Polish tax details" gap={2}>
        <FormGrid>
          <Field label="NIP" error={taxIdError}>
            <Input
              type="text"
              bind:value={taxId}
              inputmode="numeric"
              placeholder="5260000005"
              monospace
              invalid={!!taxIdError}
              autocomplete="off"
            />
          </Field>
          <Field
            label="VAT-UE number"
            hint="Needed to invoice a business in another EU country (art. 97 ust. 3)."
          >
            <Input
              type="text"
              bind:value={vatId}
              placeholder="PL5260000005"
              monospace
              autocomplete="off"
            />
          </Field>
        </FormGrid>
        <FormGrid>
          <Field label="VAT status">
            <Select
              bind:value={vatStatus}
              options={VAT_STATUS_OPTIONS}
              fullWidth
              ariaLabel="VAT status"
            />
          </Field>
          <Field
            label="Business start"
            hint="The first day of business. The VAT exemption limit is pro-rated over the first year."
          >
            <Input type="date" bind:value={businessStart} />
          </Field>
        </FormGrid>
        {#if vatStatus === 'exempt_subjective'}
          <Field label="Exemption basis" hint="Printed on every exempt invoice.">
            <Input type="text" bind:value={exemptionBasis} placeholder={DEFAULT_EXEMPTION_BASIS} />
          </Field>
        {/if}
        {#if vatStatus === 'registered'}
          <Field
            label="VAT account"
            hint="Where the VAT on an invoice is booked when it is paid; income gets the net amount. Open it in the ledger."
          >
            <Input type="text" bind:value={vatAccount} placeholder={DEFAULT_VAT_ACCOUNT} />
          </Field>
        {/if}
      </FormStack>
    {/if}

    <Field label="Automatically detect invoice payments" checkbox>
      <Checkbox bind:checked={detectionEnabled} disabled={saving} />
    </Field>

    {#if detectionEnabled}
      <Field label="Ledger" error={ledgerProblem}>
        <Select
          value={detectionLedger}
          onValueChange={changeLedger}
          options={ledgerOptions}
          placeholder="Choose a ledger"
          disabled={ledgersLoading || !!ledgerError || !ledgers.length || saving}
          fullWidth
          ariaLabel="Ledger"
        />
        {#if ledgersLoading}<span class="caption" role="status">Loading ledgers…</span>{/if}
      </Field>
      <Field
        label="Income account"
        error={accountProblem}
        hint="The revenue account invoice payments are booked to."
      >
        <Select
          bind:value={incomeAccount}
          options={incomeOptions}
          placeholder="Choose an income account"
          disabled={!detectionLedger ||
            loadedLedger !== detectionLedger ||
            accountsLoading ||
            !!accountError ||
            !incomeAccounts.length ||
            saving}
          fullWidth
          ariaLabel="Income account"
        />
        {#if accountsLoading}<span class="caption" role="status">Loading income accounts…</span
          >{/if}
      </Field>
    {/if}
  </div>
</FormModal>

<style>
  .key-value {
    color: var(--text-secondary);
  }
</style>
