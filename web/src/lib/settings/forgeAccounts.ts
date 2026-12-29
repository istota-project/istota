import {
  deleteCommitIdentity,
  deleteForgeAccount,
  getForgeAccounts,
  saveCommitIdentity,
  saveForgeAccount,
  type CommitIdentity,
  type ForgeAccountInput,
  type ForgeAccountsSettings,
} from '$lib/api';

/** Whose accounts the card shows: the calls for one owner. */
export interface ForgeAccountsApi {
  load: () => Promise<ForgeAccountsSettings>;
  saveAccount: (forge: string, input: ForgeAccountInput) => Promise<unknown>;
  deleteAccount: (forge: string) => Promise<unknown>;
  saveIdentity: (input: CommitIdentity) => Promise<unknown>;
  deleteIdentity: () => Promise<unknown>;
}

/** The signed-in user's own. */
export const userForgeAccounts: ForgeAccountsApi = {
  load: () => getForgeAccounts(),
  saveAccount: (forge, input) => saveForgeAccount(forge, input),
  deleteAccount: (forge) => deleteForgeAccount(forge),
  saveIdentity: (input) => saveCommitIdentity(input),
  deleteIdentity: () => deleteCommitIdentity(),
};

interface ForgeTerms {
  /** What the forge calls the account a repository belongs to. */
  owner: string;
  request: string;
  /** What a token needs, and the page that makes one, below the server's address. */
  token?: {
    scopes: string[];
    /** What to choose for each scope, on a page where that is a choice. */
    level?: string;
    path: string;
    params?: Record<string, string>;
  };
}

const TERMS: Record<string, ForgeTerms> = {
  gitlab: {
    owner: 'Default namespace',
    request: 'merge request',
    token: {
      scopes: ['api'],
      path: '/-/user_settings/personal_access_tokens',
      params: { name: 'Istota', scopes: 'api' },
    },
  },
  github: {
    owner: 'Default owner',
    request: 'pull request',
    token: {
      scopes: ['repo'],
      path: '/settings/tokens/new',
      params: { description: 'Istota', scopes: 'repo' },
    },
  },
  gitea: {
    owner: 'Default owner',
    request: 'pull request',
    // The page takes no values from its address.
    token: {
      scopes: ['repository', 'issue'],
      level: 'Read and write',
      path: '/user/settings/applications',
    },
  },
};

export function forgeTerms(forge: string): ForgeTerms {
  return TERMS[forge] ?? { owner: 'Default owner', request: 'pull request' };
}

/** An address in the form the server accepts one, or null: https, no user name, `?` or `#`. */
function parseServer(address: string): URL | null {
  const text = address.trim();
  if (!/^https:\/\//i.test(text) || /[?#]/.test(text)) return null;
  try {
    const url = new URL(text);
    return url.username || url.password ? null : url;
  } catch {
    return null;
  }
}

function spelling(address: string): string {
  return (parseServer(address)?.href ?? address.trim()).replace(/\/+$/, '');
}

/** Whether two addresses are one server, so that a stored token may stay with it. */
export function sameServer(a: string, b: string): boolean {
  return spelling(a) === spelling(b);
}

export function isServerAddress(address: string): boolean {
  return parseServer(address) !== null;
}

/** `https://git.example.com/` as a person names it: `git.example.com`. */
export function serverName(address: string): string {
  return spelling(address).replace(/^https:\/\//i, '');
}

/** Where a token is made on the server typed in the form, or null for anything but one. */
export function tokenPageUrl(forge: string, address: string): string | null {
  const page = forgeTerms(forge).token;
  const url = parseServer(address);
  if (!page || !url) return null;
  url.pathname = url.pathname.replace(/\/+$/, '') + page.path;
  url.search = new URLSearchParams(page.params).toString();
  return url.href;
}
