/**
 * The code written after an imported row's amount (`SignedValue`'s `suffix`).
 * None for USD, which every row was before rows had a currency and which a
 * row naming none still is; a ledger entry's position carries its own code.
 */
export function currencySuffix(currency: string | null | undefined): string | undefined {
  return currency && currency !== 'USD' ? ` ${currency}` : undefined;
}
