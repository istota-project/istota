/**
 * The mail provider list of setup and the admin Configuration page, and what
 * DNS says about the bot's mail domain, in words.
 *
 * The records are the server's (`src/istota/mail/providers.py`), sent whole.
 * `fieldsAfterChoice` is its `fields_after_choice`: both are held to
 * `mailProviders.fixture.json`.
 */
import type {
  MailCapability,
  MailDomainCheck,
  MailProvider,
  MailProviderStep,
  MailSuggestion,
} from '$lib/api';

/** The provider a page knows by an empty id, as a select's value. */
export const OTHER = 'other';

export interface MailConnection {
  imap_host: string;
  imap_port: number;
  smtp_host: string;
  smtp_port: number;
  authserv_id: string;
}

/** What each field holds while nobody has answered it. */
export const UNSET: MailConnection = {
  imap_host: '',
  imap_port: 993,
  smtp_host: '',
  smtp_port: 587,
  authserv_id: '',
};

export function findProvider(providers: MailProvider[], id: string): MailProvider | undefined {
  return providers.find((p) => p.id === id);
}

/** The select's options. A stored id this list lacks, from a later release,
 *  stays as itself, so opening the page does not change it. */
export function providerOptions(
  providers: MailProvider[],
  current = '',
): { value: string; label: string }[] {
  const options = providers.map((p) => ({ value: p.id || OTHER, label: p.name }));
  if (current && !findProvider(providers, current))
    options.push({ value: current, label: current });
  return options;
}

/**
 * The connection fields once `chosenId` is picked in place of `previousId`. A
 * field the new record has takes its value; one it lacks is emptied only when
 * it still holds the previous provider's.
 */
export function fieldsAfterChoice(
  providers: MailProvider[],
  previousId: string,
  chosenId: string,
  current: MailConnection,
): MailConnection {
  const next: Record<string, string | number> = { ...current };
  if (previousId === chosenId) return { ...current };
  const previous = findProvider(providers, previousId);
  const chosen = findProvider(providers, chosenId);
  for (const [name, unset] of Object.entries(UNSET)) {
    const field = name as keyof MailConnection;
    const known = chosen?.[field];
    const before = previous?.[field];
    if (known !== null && known !== undefined) next[field] = known;
    else if (before && next[field] === before) next[field] = unset;
  }
  return next as unknown as MailConnection;
}

const CAPABILITY: Record<MailCapability, string> = {
  yes: 'Yes',
  no: 'No',
  unknown: 'Not documented',
};

export function capabilityRows(provider: MailProvider): { label: string; value: string }[] {
  return [
    { label: 'A catch-all for the domain', value: CAPABILITY[provider.catch_all] },
    { label: 'A subdomain as the mail domain', value: CAPABILITY[provider.subdomain] },
    { label: 'Sending as any address at the domain', value: CAPABILITY[provider.send_as] },
  ];
}

export function splitSteps(provider: MailProvider): {
  always: MailProviderStep[];
  catchall: MailProviderStep[];
} {
  return {
    always: provider.steps.filter((s) => !s.catchall_only),
    catchall: provider.steps.filter((s) => s.catchall_only),
  };
}

export interface MailDomainNote {
  variant: 'info' | 'warn' | 'success';
  text: string;
  /** Asking DNS again could change it. */
  retry?: boolean;
}

/** Why an address is suggested, or why none is. */
export function suggestionNote(
  suggestion: MailSuggestion,
  names: { bot: string; provider: string },
): MailDomainNote | null {
  const { state, domain, reason, address } = suggestion;
  const mx = suggestion.mx.join(', ');
  if (state === 'none') return null;
  if (state === 'failed')
    return {
      variant: 'warn',
      retry: true,
      text: `Could not check whether ${domain} already has mail, so no address is suggested.`,
    };
  if (state === 'elsewhere')
    return {
      variant: 'warn',
      retry: true,
      text: `${domain} already has its mail at another server (${mx}), so no address there is suggested.`,
    };
  if (state === 'ask')
    return {
      variant: 'info',
      retry: true,
      text: `${domain} already has a mail server: ${mx}. If that is the one ${names.bot} will use, its address can be ${address}.`,
    };
  if (reason === 'tunnel' || reason === 'cname') {
    const name = domain.replace(/^mail\./, '');
    return {
      variant: 'info',
      text:
        `Suggested: ${address}. ${name} ${reason === 'tunnel' ? 'goes through a tunnel' : 'is a CNAME'}, ` +
        `and DNS allows no MX record at such a name, so the mail domain has mail. in front.`,
    };
  }
  if (reason === 'matches')
    return {
      variant: 'success',
      text: `Suggested: ${address}. ${domain} already has its mail at ${names.provider}.`,
    };
  if (reason === 'no_mail')
    return {
      variant: 'info',
      text: `Suggested: ${address}. DNS says that ${domain} takes no mail, so its MX record has to be replaced.`,
    };
  return {
    variant: 'info',
    text:
      `Suggested: ${address}. Use it only if nobody else has mail at ${domain}: its MX record will ` +
      `point at your mail provider. If your DNS provider refuses an MX record for ${domain}, use ` +
      `mail.${domain}.`,
  };
}

/** Where mail for a typed address's domain goes. */
export function domainNote(
  check: MailDomainCheck,
  names: { bot: string; provider: string },
): MailDomainNote | null {
  const { state, domain } = check;
  const mx = check.mx.join(', ');
  switch (state) {
    case 'ok':
      return { variant: 'success', text: `Mail for ${domain} goes to ${names.provider}.` };
    case 'elsewhere':
      return {
        variant: 'warn',
        retry: true,
        text: `Mail for ${domain} goes to ${mx}, which is not ${names.provider}'s. Mail to ${names.bot} goes there until DNS is changed.`,
      };
    case 'mx':
      return {
        variant: 'info',
        retry: true,
        text: `Mail for ${domain} goes to ${mx}. Check that this is the server ${names.bot} reads.`,
      };
    case 'none':
      return {
        variant: 'info',
        retry: true,
        text: `${domain} has no MX record yet, so no mail reaches ${names.bot} until you add your provider's.`,
      };
    case 'no_mail':
      return {
        variant: 'info',
        retry: true,
        text: `DNS says that ${domain} takes no mail. Replace its MX record with your provider's.`,
      };
    case 'cname':
      return {
        variant: 'warn',
        retry: true,
        text: `${domain} is a CNAME, and DNS allows no MX record at such a name. Use another domain, like mail.${domain}.`,
      };
    case 'failed':
      return {
        variant: 'warn',
        retry: true,
        text: `Could not check where mail for ${domain} goes.`,
      };
    default:
      return null;
  }
}
