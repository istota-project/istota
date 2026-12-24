<script lang="ts">
  import { Alert, Button, Checkbox, Field, Input, SecretField, Select, TextArea } from '@minot/ui';
  import { formatList, parseList } from '@minot/ui/ui/parse';
  import { VPN_PARTS, VPN_PROVIDERS, VPN_WHEN_DOWN } from '$lib/vpn';
  import ConnectionCard from './ConnectionCard.svelte';
  import SetupMore from './SetupMore.svelte';
  import type { SetupDraftStore } from './setupDraft.svelte';
  import { parseWireGuard, readWireGuardFile, type WireGuardResult } from './wireguardFile';

  interface Props {
    draft: SetupDraftStore;
    errors: Record<string, string>;
    botName: string;
  }

  let { draft, errors, botName }: Props = $props();

  const PROVIDER_OPTIONS = Object.entries(VPN_PROVIDERS).map(([value, label]) => ({
    value,
    label,
  }));

  const WHEN_DOWN_OPTIONS = Object.entries(VPN_WHEN_DOWN).map(([value, label]) => ({
    value,
    label,
  }));

  const on = $derived(draft.flag('vpn_enabled', false));
  const provider = $derived(draft.text('vpn_provider'));
  const providerName = $derived(VPN_PROVIDERS[provider] ?? '');
  const custom = $derived(provider === 'custom');
  // Unanswered is every part, as it is for a config without the key.
  const uses = $derived(draft.has('vpn_uses') ? draft.list('vpn_uses') : Object.keys(VPN_PARTS));
  const allSites = $derived(draft.flag('vpn_all_sites', false));

  // The boxes' own text: the draft holds the entries, and a half-typed comma
  // or a new line is not one yet.
  function websites(): Record<string, string> {
    return {
      vpn_hosts: draft.list('vpn_hosts').join('\n'),
      vpn_direct_hosts: draft.list('vpn_direct_hosts').join('\n'),
    };
  }
  function exits(): Record<string, string> {
    return {
      vpn_countries: formatList(draft.list('vpn_countries')),
      vpn_cities: formatList(draft.list('vpn_cities')),
      vpn_relays: formatList(draft.list('vpn_relays')),
    };
  }
  let hosts = $state(websites());
  let places = $state(exits());

  // An entry a provider has no use for shows only where it was refused, so a
  // re-run over a hand-written config can empty it.
  const askCountry = $derived((!custom && provider !== 'windscribe') || !!errors.vpn_countries);
  const askCity = $derived(!custom || !!errors.vpn_cities);
  const askRelays = $derived(!custom || !!errors.vpn_relays);
  const cityFirst = $derived(provider === 'windscribe');
  const anywhere = $derived(
    !custom &&
      !['vpn_countries', 'vpn_cities', 'vpn_relays'].some((field) => draft.list(field).length),
  );
  const anywhereNote = $derived(
    anywhere
      ? `With no ${cityFirst ? 'city' : 'country'} here, the VPN can leave from anywhere.`
      : undefined,
  );
  const relaysNote = $derived(
    draft.list('vpn_relays').length ? 'The servers under More options decide this.' : undefined,
  );

  /** The file's text and what came of reading it: on this screen alone. */
  let pasted = $state('');
  let fileError = $state('');
  let filled = $state('');
  let picker = $state<HTMLInputElement>();

  function chooseProvider(next: string) {
    if (next === provider) return;
    if (provider) {
      // They belong to the other provider's account.
      for (const field of ['vpn_address', 'vpn_endpoint', 'vpn_public_key']) draft.set(field, '');
      draft.clearSecret('vpn_private_key');
      draft.clearSecret('vpn_preshared_key');
      setPlaces('vpn_relays', '');
    }
    if (next === 'custom') setPlaces('vpn_cities', '');
    if (next === 'custom' || next === 'windscribe') setPlaces('vpn_countries', '');
    draft.set('vpn_provider', next);
    fileError = filled = '';
  }

  function setUse(part: string, used: boolean) {
    draft.set(
      'vpn_uses',
      Object.keys(VPN_PARTS).filter((name) => (name === part ? used : uses.includes(name))),
    );
  }

  function setHosts(field: string, text: string) {
    hosts[field] = text;
    draft.set(field, parseList(text.replace(/[\s,]+/g, '\n'), { separator: '\n' }));
  }

  function setPlaces(field: string, text: string) {
    places[field] = text;
    draft.set(field, parseList(text));
  }

  function take(result: WireGuardResult): boolean {
    filled = '';
    fileError = result.ok ? '' : result.message;
    if (!result.ok) return false;
    const { file } = result;
    draft.setSecret('vpn_private_key', file.privateKey);
    // One left from an earlier file would stop the new key from working.
    if (file.presharedKey) draft.setSecret('vpn_preshared_key', file.presharedKey);
    else draft.clearSecret('vpn_preshared_key');
    draft.set('vpn_address', file.address);
    if (custom) {
      draft.set('vpn_endpoint', file.endpoint);
      draft.set('vpn_public_key', file.publicKey);
    }
    pasted = '';
    filled = custom
      ? 'Filled in the fields below from the file.'
      : `Filled in the address and the ${file.presharedKey ? 'keys' : 'key'} from the file.`;
    return true;
  }

  async function chosen(event: Event) {
    const input = event.currentTarget as HTMLInputElement;
    const file = input.files?.[0];
    if (!file) return;
    const result = await readWireGuardFile(file);
    // The same file can be chosen again after it was fixed.
    input.value = '';
    take(result);
  }

  /** Next with text still in the box reads it, rather than leaving it behind. */
  export function precheck(): Record<string, string> | null {
    if (!on || !provider || !pasted.trim()) return null;
    return take(parseWireGuard(pasted)) ? null : { vpn_file: fileError };
  }

  const input = (e: Event) => (e.currentTarget as HTMLInputElement).value;
</script>

<div class="vstack">
  <p>
    Most installs don't need this. Some websites turn away servers, or visitors from other
    countries. {botName} can read those, or every website, through a VPN you have an account with. Mail,
    chat and AI models still connect directly.
  </p>

  <ConnectionCard
    title="Read websites through a VPN"
    description="Only the websites you list, or all of them."
    added={on}
    onAdd={() => draft.set('vpn_enabled', true)}
    onRemove={() => draft.set('vpn_enabled', false)}
  >
    <Field label="VPN provider" error={errors.vpn_provider}>
      <Select
        fullWidth
        size="md"
        value={provider}
        options={PROVIDER_OPTIONS}
        placeholder="Choose a provider"
        onValueChange={chooseProvider}
      />
    </Field>
    {#if provider}
      <Field label="WireGuard file" wide error={fileError}>
        {#snippet description()}
          {#if custom}
            Paste the file for your server, or choose it.
          {:else if providerName}
            On {providerName}'s website, make a WireGuard configuration for {botName} alone, then paste
            the file or choose it. Which server the file is for doesn't matter.
          {:else}
            Paste the file from your provider, or choose it.
          {/if}
          It is read here in your browser and never sent; only the fields below are.
        {/snippet}
        <TextArea
          bind:value={pasted}
          rows={5}
          monospace
          autocomplete="off"
          autocapitalize="none"
          spellcheck={false}
          placeholder="[Interface]"
          invalid={!!fileError}
          oninput={() => (fileError = '')}
        />
      </Field>
      <div class="hstack file-actions">
        <Button variant="secondary" onclick={() => picker?.click()}>Choose a file</Button>
        {#if pasted.trim()}
          <Button variant="secondary" onclick={() => take(parseWireGuard(pasted))}
            >Use this text</Button
          >
        {/if}
        <input
          bind:this={picker}
          type="file"
          hidden
          aria-label="Choose a WireGuard file"
          onchange={chosen}
        />
      </div>
      {#if filled}
        <Alert variant="success" appearance="inline" role="status">{filled}</Alert>
      {/if}

      <Field
        label="Address"
        description="The IPv4 address on the file's Address line."
        error={errors.vpn_address}
      >
        <Input
          value={draft.text('vpn_address')}
          placeholder="10.64.0.2/32"
          monospace
          autocapitalize="none"
          spellcheck={false}
          invalid={!!errors.vpn_address}
          oninput={(e: Event) => draft.set('vpn_address', input(e))}
        />
      </Field>
      <SecretField
        label="Private key"
        configured={draft.isSet('vpn_private_key')}
        value={draft.text('vpn_private_key')}
        error={errors.vpn_private_key}
        onValueChange={(v) => draft.setSecret('vpn_private_key', v)}
      />
      <SecretField
        label={provider === 'airvpn' ? 'Preshared key' : 'Preshared key (optional)'}
        hint="Some files have a PresharedKey line. Leave this empty if yours doesn't."
        configured={draft.isSet('vpn_preshared_key')}
        value={draft.text('vpn_preshared_key')}
        error={errors.vpn_preshared_key}
        onValueChange={(v) => draft.setSecret('vpn_preshared_key', v)}
      />
      {#if custom}
        <Field
          label="Server"
          description="Its IPv4 address and port, on the file's Endpoint line."
          error={errors.vpn_endpoint}
        >
          <Input
            value={draft.text('vpn_endpoint')}
            placeholder="192.0.2.10:51820"
            monospace
            autocapitalize="none"
            spellcheck={false}
            invalid={!!errors.vpn_endpoint}
            oninput={(e: Event) => draft.set('vpn_endpoint', input(e))}
          />
        </Field>
        <Field
          label="Server's public key"
          description="On the file's PublicKey line."
          wide
          error={errors.vpn_public_key}
        >
          <Input
            value={draft.text('vpn_public_key')}
            monospace
            autocapitalize="none"
            spellcheck={false}
            invalid={!!errors.vpn_public_key}
            oninput={(e: Event) => draft.set('vpn_public_key', input(e))}
          />
        </Field>
      {/if}

      <Field
        label="What uses the VPN"
        description="Anything left out reads every website directly, the ones below included."
        warning={uses.length
          ? undefined
          : 'Nothing uses the VPN, so every website is read directly.'}
        error={errors.vpn_uses}
      >
        <div class="parts">
          {#each Object.entries(VPN_PARTS) as [part, { label, description }] (part)}
            <Checkbox
              {label}
              {description}
              checked={uses.includes(part)}
              onchange={(used) => setUse(part, used)}
            />
          {/each}
        </div>
      </Field>
      <Field
        label="Read every website through the VPN"
        description="More websites may refuse {botName} or show a CAPTCHA, and none can be read while the VPN is down."
        error={errors.vpn_all_sites}
        checkbox
      >
        <Checkbox checked={allSites} onchange={(all) => draft.set('vpn_all_sites', all)} />
      </Field>
      {#if !allSites || errors.vpn_hosts}
        <Field
          label="Websites to read through the VPN"
          description="One per line. Each covers its subdomains: example.com covers www.example.com."
          warning={draft.list('vpn_hosts').length || !uses.length
            ? undefined
            : 'Nothing uses the VPN until a website is listed.'}
          error={errors.vpn_hosts}
        >
          <TextArea
            value={hosts.vpn_hosts}
            rows={3}
            monospace
            autocapitalize="none"
            spellcheck={false}
            placeholder="example.com"
            invalid={!!errors.vpn_hosts}
            oninput={(e: Event) => setHosts('vpn_hosts', input(e))}
          />
        </Field>
      {/if}
      {#if allSites || hosts.vpn_direct_hosts || errors.vpn_direct_hosts}
        <Field
          label="Websites to read without the VPN (optional)"
          description="One per line, with their subdomains."
          error={errors.vpn_direct_hosts}
        >
          <TextArea
            value={hosts.vpn_direct_hosts}
            rows={3}
            monospace
            autocapitalize="none"
            spellcheck={false}
            placeholder="example.com"
            invalid={!!errors.vpn_direct_hosts}
            oninput={(e: Event) => setHosts('vpn_direct_hosts', input(e))}
          />
        </Field>
      {/if}

      <Field
        label="If the VPN stays down"
        description="Reading directly uses this server's own address. Your choice is only saved for now: in this version those reads fail while the VPN is down."
        error={errors.vpn_when_down}
      >
        <Select
          fullWidth
          size="md"
          value={draft.has('vpn_when_down') ? draft.text('vpn_when_down') : 'direct'}
          options={WHEN_DOWN_OPTIONS}
          placeholder="Choose one"
          onValueChange={(choice) => draft.set('vpn_when_down', choice)}
        />
      </Field>

      {#if askCountry}
        <Field
          label="Country it leaves from"
          description="In English, such as Poland. Separate several with commas."
          warning={cityFirst ? undefined : (anywhereNote ?? relaysNote)}
          error={errors.vpn_countries}
        >
          <Input
            value={places.vpn_countries}
            placeholder="Any country"
            invalid={!!errors.vpn_countries}
            oninput={(e: Event) => setPlaces('vpn_countries', input(e))}
          />
        </Field>
      {/if}
      {#if cityFirst}
        <Field
          label="City it leaves from"
          description="In English, such as Warsaw. Separate several with commas."
          warning={anywhereNote ?? relaysNote}
          error={errors.vpn_cities}
        >
          <Input
            value={places.vpn_cities}
            placeholder="Any city"
            invalid={!!errors.vpn_cities}
            oninput={(e: Event) => setPlaces('vpn_cities', input(e))}
          />
        </Field>
      {/if}
      {#if askRelays || (askCity && !cityFirst)}
        <SetupMore
          label="More options"
          open={!!places.vpn_relays ||
            (!cityFirst && !!places.vpn_cities) ||
            !!errors.vpn_relays ||
            !!errors.vpn_cities}
        >
          {#if askCity && !cityFirst}
            <Field
              label="City (optional)"
              description="In the country above, such as Warsaw."
              error={errors.vpn_cities}
            >
              <Input
                value={places.vpn_cities}
                placeholder="Any city"
                invalid={!!errors.vpn_cities}
                oninput={(e: Event) => setPlaces('vpn_cities', input(e))}
              />
            </Field>
          {/if}
          {#if askRelays}
            <Field
              label="Exact servers (optional)"
              description="Your provider's own names for them, separated with commas. They are used instead of the {cityFirst
                ? 'city'
                : 'country and city'}."
              error={errors.vpn_relays}
            >
              <Input
                value={places.vpn_relays}
                monospace
                autocapitalize="none"
                spellcheck={false}
                invalid={!!errors.vpn_relays}
                oninput={(e: Event) => setPlaces('vpn_relays', input(e))}
              />
            </Field>
          {/if}
        </SetupMore>
      {/if}
      <p class="muted">
        The VPN can't be tested before {botName} is running. After setup, Admin → Connections shows whether
        it works.
      </p>
    {/if}
  </ConnectionCard>
  <p class="caption">You can add or change this later in Admin → Configuration.</p>
</div>

<style>
  p {
    margin: 0;
  }

  .parts {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
  }

  .file-actions {
    flex-wrap: wrap;
  }
</style>
