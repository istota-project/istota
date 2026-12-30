/**
 * The two per-user correspondence settings, `answer_unknown_senders` and
 * `correspondent_user_md`, with the words Settings > Email and the admin
 * user editor both show, and the resolution `mail/correspondence.py` applies.
 * One table, so the two pages never word a choice apart.
 */
import type { SelectOption } from '@minot/ui';

/** bits-ui's "nothing picked" is `''`, so unset gets a key of its own. */
export const DEFAULT_CHOICE = 'default';

export const ANSWER_UNKNOWN_LABELS = {
  off: 'Ask me before answering',
  on: 'Answer without asking',
} as const;

export const CORRESPONDENT_USER_MD_LABELS = {
  on: 'Include my profile',
  off: 'Leave my profile out',
} as const;

function chosen(value: string | undefined): 'on' | 'off' | '' {
  return value === 'on' || value === 'off' ? value : '';
}

/** Whether a stranger's first mail is answered without asking, as the server resolves it. */
export function answersUnknownSenders(
  stored: string | undefined,
  installDefault: boolean,
): boolean {
  const value = chosen(stored);
  return value ? value === 'on' : installDefault;
}

export function answerUnknownOptions(
  installDefault: boolean,
  defaultLabel: string,
): SelectOption[] {
  return [
    {
      value: DEFAULT_CHOICE,
      label: `${defaultLabel} (${ANSWER_UNKNOWN_LABELS[installDefault ? 'on' : 'off']})`,
    },
    { value: 'off', label: ANSWER_UNKNOWN_LABELS.off },
    { value: 'on', label: ANSWER_UNKNOWN_LABELS.on },
  ];
}

/**
 * `resolvedDefault` is what unset means now: on unless strangers are answered,
 * and always on for an account that answers to somebody else.
 */
export function correspondentUserMdOptions(
  resolvedDefault: boolean,
  defaultLabel: string,
): SelectOption[] {
  return [
    {
      value: DEFAULT_CHOICE,
      label: `${defaultLabel} (${CORRESPONDENT_USER_MD_LABELS[resolvedDefault ? 'on' : 'off']})`,
    },
    { value: 'on', label: CORRESPONDENT_USER_MD_LABELS.on },
    { value: 'off', label: CORRESPONDENT_USER_MD_LABELS.off },
  ];
}

/** The select's value for a stored setting; an unknown one reads as unset, as the server does. */
export function choiceValue(stored: string | undefined): string {
  return chosen(stored) || DEFAULT_CHOICE;
}

/** The stored setting for a select value. */
export function storedValue(choice: string): '' | 'on' | 'off' {
  return chosen(choice === DEFAULT_CHOICE ? '' : choice);
}
