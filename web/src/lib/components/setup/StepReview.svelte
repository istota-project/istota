<script lang="ts">
  import type { MailProvider, SetupModelDefaults, SetupSenderCheck } from '$lib/api';
  import { Button } from '@minot/ui';
  import { findProvider } from '$lib/mail/mailProviders';
  import {
    VPN_PARTS,
    VPN_PROVIDERS,
    VPN_WHEN_DOWN,
    vpnExit,
    vpnParts,
    vpnWebsites,
  } from '$lib/vpn';
  import {
    BROWSER_PROFILE,
    MODEL_TIERS,
    applyFeatureDefaults,
    moduleTitle,
    senderCheckAnswer,
    setupService,
    setupSteps,
    speechModelTitle,
    stepInfo,
    type SetupDraftStore,
    type SetupService,
    type SetupStepId,
  } from './setupDraft.svelte';

  interface Props {
    draft: SetupDraftStore;
    botName: string;
    models?: SetupModelDefaults;
    modules?: { field: string; module: string }[];
    /** The speech model a first run starts from, from `/state`. */
    speechDefault?: string;
    /** Back to a screen, from its Edit link. */
    onEdit: (step: SetupStepId) => void;
    /** A re-run: no password screen, and the username is always the account's. */
    rerun?: boolean;
    /** A re-run: what the config does with mail from the user's own address. */
    senderCheck?: SetupSenderCheck;
    mailProviders?: MailProvider[];
  }

  let {
    draft,
    botName,
    models,
    modules = [],
    speechDefault,
    onEdit,
    rerun = false,
    senderCheck,
    mailProviders = [],
  }: Props = $props();

  // A Finish reached without passing Features keeps its defaults.
  function open() {
    applyFeatureDefaults(draft, modules, speechDefault);
  }
  open();

  interface Row {
    label: string;
    value: string;
  }
  interface Group {
    step: SetupStepId;
    rows: Row[];
  }

  /** A credential appears as "set", never as its value; one typed and not
   *  yet saved counts too. */
  function secret(field: string): string {
    return draft.isSet(field) || draft.text(field) ? 'set' : 'not set';
  }

  const SERVICES: Record<SetupService, string> = {
    anthropic: 'Anthropic API key',
    openrouter: 'OpenRouter API key',
    subscription: 'Claude subscription',
    own: 'A server of your own',
  };

  const groups = $derived.by((): Group[] => {
    const nextcloud = draft.text('storage') === 'nextcloud';
    const ingress = draft.text('ingress') || 'local';
    const subscription = draft.text('brain_kind') === 'claude_code';
    const scheme = ingress === 'local' ? 'http' : 'https';
    const username: Row = { label: 'Your username', value: draft.text('user_id') };

    const welcome: Row[] = [
      { label: 'Assistant’s name', value: draft.text('bot_name') || botName },
      { label: 'Your name', value: draft.text('display_name') },
      { label: 'Your email', value: draft.text('user_email') },
      { label: 'Time zone', value: draft.text('timezone') },
    ];
    if (rerun || !nextcloud) welcome.push(username);

    const model: Row[] = [{ label: 'AI service', value: SERVICES[setupService(draft, models)] }];
    const chosen: Row[] = [];
    if (subscription) {
      model.push({ label: 'Claude Code token', value: secret('claude_code_oauth_token') });
      chosen.push({ label: 'Main model', value: 'Your Claude plan’s' });
    } else {
      model.push({ label: 'API key', value: secret('native_api_key') });
      const main = draft.text('native_model');
      chosen.push({ label: 'Main model', value: main });
      for (const { field, title } of MODEL_TIERS) {
        const own = draft.text(field);
        chosen.push({ label: title, value: own && own !== main ? own : 'Same as the main model' });
      }
    }

    const address: Row[] = [
      {
        label: 'People reach it',
        value:
          ingress === 'direct'
            ? 'On the internet, at its own web address'
            : ingress === 'proxied'
              ? 'Behind your proxy'
              : 'Only on this computer',
      },
      { label: 'Web address', value: `${scheme}://${draft.text('hostname')}` },
    ];
    if (ingress === 'proxied') {
      address.push({ label: 'Proxy address', value: draft.text('upstream_proxy') });
      address.push({
        label: 'Listens on',
        value: `${draft.text('listen_addr')}:${draft.text('listen_port')}`,
      });
    }

    const files: Row[] = [
      {
        label: 'Files',
        value:
          nextcloud && draft.text('workspace') !== 'local' ? 'In your Nextcloud' : 'On this server',
      },
    ];
    if (nextcloud) {
      files.push(
        {
          label: 'Nextcloud address',
          value: draft.text('nextcloud_public_url') || draft.text('nextcloud_url'),
        },
        { label: 'Assistant’s Nextcloud username', value: draft.text('nextcloud_username') },
        { label: 'App password', value: secret('nextcloud_app_password') },
        ...(rerun ? [] : [username]),
        {
          label: 'Chat in Nextcloud Talk',
          value: draft.flag('talk_enabled', false) ? 'Yes' : 'No',
        },
      );
    }

    const connections: Row[] = [];
    if (draft.flag('email_enabled', false)) {
      const provider = draft.text('email_provider');
      connections.push(
        {
          label: 'Mail provider',
          value: findProvider(mailProviders, provider)?.name ?? (provider || 'Other'),
        },
        { label: 'Email', value: `${draft.text('imap_user')} on ${draft.text('imap_host')}` },
        { label: 'Email password', value: secret('imap_password') },
        {
          label: 'Sender check',
          value: {
            verify: `Verdict from ${draft.text('authserv_id')}`,
            gate: 'Asks you about every mail from your own address',
            off: 'Trusts the From: line, as before',
          }[senderCheckAnswer(draft.text('authserv_id'), senderCheck)],
        },
      );
    } else {
      connections.push({ label: 'Email', value: 'Not connected' });
    }
    if (!nextcloud) {
      if (draft.text('caldav_url')) {
        connections.push(
          { label: 'Calendar', value: draft.text('caldav_url') },
          { label: 'Calendar password', value: secret('caldav_password') },
        );
      } else {
        connections.push({ label: 'Calendar', value: 'Not connected' });
      }
    }

    const on: string[] = [];
    const off: string[] = [];
    for (const { field, module } of modules) {
      (draft.flag(field, true) ? on : off).push(moduleTitle(module));
    }
    (draft.list('profiles').includes(BROWSER_PROFILE) ? on : off).push('Web browsing');
    const features: Row[] = [{ label: 'On', value: on.join(', ') || 'Nothing' }];
    if (off.length) features.push({ label: 'Off', value: off.join(', ') });
    if (draft.has('speech_model')) {
      const speech = draft.text('speech_model');
      features.push({ label: 'Voice messages', value: speech ? speechModelTitle(speech) : 'Off' });
    }

    const vpn: Row[] = [];
    if (draft.flag('vpn_enabled', false)) {
      const provider = draft.text('vpn_provider');
      vpn.push(
        { label: 'Provider', value: VPN_PROVIDERS[provider] ?? 'Not chosen' },
        {
          label: 'Used by',
          value:
            vpnParts(draft.has('vpn_uses') ? draft.list('vpn_uses') : Object.keys(VPN_PARTS)) ||
            'Nothing',
        },
        {
          label: 'Websites',
          value:
            vpnWebsites(
              draft.flag('vpn_all_sites', false),
              draft.list('vpn_hosts'),
              draft.list('vpn_direct_hosts'),
            ) || 'None yet',
        },
        {
          label: 'If it stays down',
          value:
            VPN_WHEN_DOWN[draft.has('vpn_when_down') ? draft.text('vpn_when_down') : 'direct'] ??
            'Not chosen',
        },
        {
          label: 'Leaves from',
          value: vpnExit({
            provider,
            endpoint: draft.text('vpn_endpoint'),
            relays: draft.list('vpn_relays'),
            cities: draft.list('vpn_cities'),
            countries: draft.list('vpn_countries'),
          }),
        },
        { label: 'Private key', value: secret('vpn_private_key') },
        { label: 'Preshared key', value: secret('vpn_preshared_key') },
      );
    } else {
      vpn.push({ label: 'VPN', value: 'Not used' });
    }

    const shown = setupSteps(rerun).map((s) => s.id);
    const all: Group[] = [
      { step: 'welcome', rows: welcome },
      { step: 'account', rows: [{ label: 'Password', value: secret('password') }] },
      { step: 'model', rows: model },
      { step: 'models', rows: chosen },
      { step: 'address', rows: address },
      { step: 'nextcloud', rows: files },
      { step: 'connections', rows: connections },
      { step: 'features', rows: features },
      { step: 'vpn', rows: vpn },
    ];
    return all.filter((g) => shown.includes(g.step));
  });
</script>

<div class="step">
  <p>
    Check your answers, then finish. {botName}
    {rerun ? 'stops and starts again with them' : 'starts once setup is done'}.
  </p>
  {#each groups as group (group.step)}
    {@const title = stepInfo(group.step).title}
    <section
      class="vstack"
      style:--vstack-gap="var(--space-2)"
      aria-label={title}
      data-review-step={group.step}
    >
      <div class="card-head">
        <h3 class="micro-label">{title}</h3>
        <Button
          variant="secondary"
          size="sm"
          ariaLabel="Edit {title}"
          onclick={() => onEdit(group.step)}>Edit</Button
        >
      </div>
      <dl class="kv">
        {#each group.rows as row (row.label)}
          <dt>{row.label}</dt>
          <dd>{row.value}</dd>
        {/each}
      </dl>
    </section>
  {/each}
</div>

<style>
  .step {
    display: flex;
    flex-direction: column;
    gap: var(--space-4);
  }

  p,
  h3,
  dl {
    margin: 0;
  }

  .step .card-head {
    align-items: center;
  }

  dd {
    margin: 0;
    overflow-wrap: anywhere;
  }
</style>
