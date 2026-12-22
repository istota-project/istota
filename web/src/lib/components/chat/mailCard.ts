/**
 * The mail card's data, one shape for both directions (hidden email threads,
 * stage 3). Every field comes from stored metadata or the stored body, never
 * from model text and never from a raw header read at render time.
 */
import { formatDateTime } from '@minot/ui/dateFormat';
import type {
  MailAddress,
  MailAttachment,
  MailDiscuss,
  OutgoingMailState,
  ReceivedMail,
} from '$lib/api';
import type { ChatMessage } from '$lib/stores/segments';
import type { Component } from 'svelte';
import { BadgeCheck, ShieldCheck, ShieldQuestion, ShieldX } from '@lucide/svelte';

export type MailDirection = 'in' | 'out';

export interface MailCardData {
  direction: MailDirection;
  from?: MailAddress;
  to: MailAddress[];
  cc: MailAddress[];
  subject: string;
  date: string;
  body: string;
  rest: string;
  attachments: MailAttachment[];
  labels: Record<string, string>;
  notePath?: string;
  // An email thread's card with no note: the private room to discuss it in,
  // with the composer linked to the thread (section 0c). Outranks `notePath`
  // where the page can act on it.
  discuss?: MailDiscuss;
  // No stored metadata behind the card: no recipients, attachments or badge,
  // and no headers to show.
  fallback: boolean;
  senderCheck?: 'verified' | 'failed' | 'none';
  trusted?: boolean;
  messageId?: string;
  inReplyTo?: string;
  state?: OutgoingMailState;
  // An outgoing body converted from the mail's HTML part: it renders as markdown.
  markdown?: boolean;
}

export function receivedCard(mail: ReceivedMail): MailCardData {
  return {
    direction: 'in',
    from: mail.from,
    to: mail.to ?? [],
    cc: mail.cc ?? [],
    subject: mail.subject ?? '',
    date: mail.date ?? '',
    body: mail.new_text ?? '',
    rest: mail.rest ?? '',
    attachments: mail.attachments ?? [],
    labels: mail.labels ?? {},
    notePath: mail.note_path || undefined,
    discuss: mail.discuss ?? undefined,
    fallback: !!mail.fallback,
    senderCheck: mail.fallback ? undefined : mail.sender_check,
    trusted: mail.fallback ? undefined : mail.trusted,
    messageId: mail.message_id || undefined,
    inReplyTo: mail.in_reply_to || undefined,
  };
}

/** An outgoing card: the mailed text is `mail.body` where it differs from the
 *  row, which is otherwise the mailed body itself. */
export function sentCard(
  mail: NonNullable<ChatMessage['mail']>,
  text: string,
  date = '',
): MailCardData {
  return {
    direction: 'out',
    to: mail.to.map((address) => ({ name: '', address })),
    cc: mail.cc.map((address) => ({ name: '', address })),
    subject: mail.subject ?? '',
    date,
    body: mail.body ?? text,
    rest: '',
    attachments: [],
    labels: mail.labels ?? {},
    notePath: mail.notePath,
    discuss: mail.discuss,
    fallback: true,
    state: mail.state,
    markdown: mail.markdown,
  };
}

/** How a card names one address: "you", the bot's name, the header's display
 *  name, or the address itself. */
export function addressLabel(person: MailAddress, labels: Record<string, string>): string {
  const assigned = labels[person.address.toLowerCase()];
  if (assigned) return assigned;
  const name = person.name.trim();
  // A display name is the sender's text: one reading as a label the server
  // assigns ("you", the bot's name) gets its address beside it.
  const reserved = new Set(['you', ...Object.values(labels)].map((l) => l.toLowerCase()));
  if (name && reserved.has(name.toLowerCase())) return `${name} <${person.address}>`;
  return name || person.address;
}

export function formatSize(bytes: number | undefined): string {
  if (typeof bytes !== 'number' || !Number.isFinite(bytes) || bytes < 0) return '';
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

export type SenderCheck = 'trusted' | 'verified' | 'unverified' | 'failed';

/** How each sender check is named and drawn: the label is the icon's hover
 *  text and accessible name. */
export const SENDER_CHECKS: Record<SenderCheck, { label: string; icon: Component; warn: boolean }> =
  {
    trusted: { label: 'Trusted sender', icon: BadgeCheck, warn: false },
    verified: { label: 'Verified sender', icon: ShieldCheck, warn: false },
    unverified: { label: 'Unverified sender', icon: ShieldQuestion, warn: false },
    failed: { label: 'Failed sender check', icon: ShieldX, warn: true },
  };

/** The incoming card's sender check; null on an outgoing or fallback card. */
export function senderCheck(card: MailCardData): SenderCheck | null {
  if (card.direction !== 'in' || card.fallback) return null;
  if (card.trusted) return 'trusted';
  if (card.senderCheck === 'verified') return 'verified';
  if (card.senderCheck === 'failed') return 'failed';
  return 'unverified';
}

/** The marks the From line carries, in order. A trusted sender whose check
 *  failed gets the failure beside the trust mark: the trust list matches the
 *  From address alone, so a forged trusted address is the case to flag. */
export function senderMarks(card: MailCardData): SenderCheck[] {
  const check = senderCheck(card);
  if (!check) return [];
  if (check === 'trusted' && card.senderCheck === 'failed') return ['trusted', 'failed'];
  return [check];
}

export const MAIL_STATE_LABELS: Record<OutgoingMailState, string> = {
  sent: 'Sent',
  held: 'Held for your approval',
  failed: 'Not sent',
  discarded: 'Discarded',
  unconfirmed: 'May have been sent',
};

/** A header date as the reader's locale writes it, or as stored when it does
 *  not parse. */
export function formatMailDate(value: string): string {
  return formatDateTime(value, { dateStyle: 'medium', timeStyle: 'short' });
}
