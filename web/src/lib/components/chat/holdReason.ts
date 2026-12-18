/** Why the approval gate held a draft, as the end of a sentence ("held because …"). */
export function holdReasonLabel(reason: string | null | undefined): string {
  return reason === 'all_mode'
    ? 'every outbound message needs approval'
    : 'a recipient is not on your trusted list';
}
