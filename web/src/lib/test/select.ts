/**
 * The accessible name of a `Select` trigger, for `getByRole('button', { name })`.
 *
 * Since @minot/ui 0.9.0 a trigger is named by its label followed by the option
 * it shows ("Ledger Business", or the placeholder), so a test that knows only
 * the label matches the start of the name.
 */
export function selectName(label: string): RegExp {
  const escaped = label.replace(/[.*+?^${}()|[\]\\/]/g, '\\$&');
  return new RegExp(`^${escaped}(?: |$)`);
}
