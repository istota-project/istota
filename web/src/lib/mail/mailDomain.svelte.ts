/**
 * Asks the server what DNS says about the bot's mail domain, and keeps the
 * newest answer with the address it was asked about.
 */
import { latest } from '@minot/ui/ui/latest';
import type { MailDomainAnswer } from '$lib/api';

export interface MailDomainStore {
  readonly answer: MailDomainAnswer | null;
  /** The address the answer is about. */
  readonly address: string;
  readonly checking: boolean;
  /** The request itself failed, so there is no answer. */
  readonly failed: boolean;
  /** The answer, or null when it failed or a later request replaced it. */
  check(provider: string, address: string): Promise<MailDomainAnswer | null>;
  clear(): void;
  dispose(): void;
}

export function createMailDomain(
  ask: (provider: string, address: string) => Promise<MailDomainAnswer>,
): MailDomainStore {
  let answer = $state<MailDomainAnswer | null>(null);
  let address = $state('');
  let checking = $state(false);
  let failed = $state(false);
  const asks = latest();

  return {
    get answer() {
      return answer;
    },
    get address() {
      return address;
    },
    get checking() {
      return checking;
    },
    get failed() {
      return failed;
    },
    async check(provider, asked) {
      const current = asks.next();
      checking = true;
      failed = false;
      let got: MailDomainAnswer | null = null;
      try {
        got = await ask(provider, asked);
      } catch {
        got = null;
      }
      if (!current()) return null;
      checking = false;
      failed = got === null;
      answer = got;
      address = asked;
      return got;
    },
    clear() {
      asks.invalidate();
      answer = null;
      address = '';
      checking = failed = false;
    },
    dispose() {
      asks.dispose();
    },
  };
}
