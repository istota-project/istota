import type { ResolvedNotification } from '$lib/api';

/** Whether an item can be dismissed at all, in its detail or with the rest. */
export function canDismiss(item: ResolvedNotification): boolean {
  return item.dismissible !== false;
}

/** The items "Dismiss all" clears: what needs no answer and no action. */
export function clearable(items: ResolvedNotification[]): ResolvedNotification[] {
  // `actionable` for a server from before `needs_action`.
  return items.filter((item) => canDismiss(item) && !(item.needs_action ?? item.actionable));
}

/** What the question says before `cleared` go, a line each, with `listed` on
 * screen and `unlisted` more open than the list shows. */
export function dismissAllLines(
  cleared: ResolvedNotification[],
  listed: number,
  unlisted: number,
): string[] {
  const lines: string[] = [];

  const staying = listed - cleared.length;
  if (staying === 1) lines.push('1 that needs an answer or an action stays.');
  else if (staying > 1) lines.push(`${staying} that need an answer or an action stay.`);
  if (unlisted > 0) lines.push(`${unlisted} more that the list does not show also stay.`);

  const one = cleared.length === 1;
  const shared = cleared.filter((item) => item.from_account);
  if (shared.length) {
    const accounts = new Intl.ListFormat('en').format(
      new Set(shared.map((item) => item.from_account!.label)),
    );
    const which = one ? 'It is' : shared.length === 1 ? '1 is' : `${shared.length} are`;
    lines.push(`${which} from ${accounts}, and will be gone for everyone who sees them.`);
  }

  lines.push(`You can't open ${one ? 'it' : 'them'} again afterwards.`);
  return lines;
}
