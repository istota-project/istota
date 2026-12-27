import { fireEvent, screen } from '@testing-library/svelte';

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

/** Opens a `Select` by its trigger and picks an option by its label. */
export async function pickOption(trigger: HTMLElement, option: string | RegExp): Promise<void> {
  await fireEvent.pointerDown(trigger, { pointerType: 'mouse', button: 0 });
  await fireEvent.pointerUp(trigger, { pointerType: 'mouse', button: 0 });
  await fireEvent.click(trigger);
  const choice = await screen.findByRole('option', { name: option });
  await fireEvent.pointerUp(choice, { pointerType: 'mouse', button: 0 });
  await fireEvent.click(choice);
}
