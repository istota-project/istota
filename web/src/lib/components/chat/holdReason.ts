import { english, type T } from '$lib/i18n/strings';

/**
 * Why the approval gate held a draft, as the end of a sentence ("held because …").
 * `t` is the review page's translator; chat passes none and reads English.
 */
export function holdReasonLabel(reason: string | null | undefined, t: T = english): string {
  return reason === 'all_mode'
    ? t('page.hold_reason.all_mode', 'every outbound message needs approval')
    : t('page.hold_reason.untrusted_recipient', 'a recipient is not on your trusted list');
}
