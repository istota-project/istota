import type { UserContact } from '$lib/api';

/**
 * The addresses an `email` briefing source reads mail to. A shared block and a
 * group briefing are read by others, so for them it is the shared address
 * alone; `own` is the user's own briefing. Undefined when the server does not say.
 */
export function newsletterAddresses(
  contact: UserContact | undefined,
  { own }: { own: boolean },
): string[] | undefined {
  if (contact?.shared_address === undefined) return undefined;
  const addresses = [contact.shared_address, own ? contact.bot_address : null];
  return addresses.filter((address): address is string => !!address);
}
