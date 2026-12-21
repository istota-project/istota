import { afterEach, expect, it } from 'vitest';
import { cleanup, render, screen } from '@testing-library/svelte';
import TaxDisclaimer from './TaxDisclaimer.svelte';

afterEach(cleanup);

it('says the estimate covers US self-employment tax only, with no guarantee', () => {
  render(TaxDisclaimer);
  expect(screen.getByText(/Only US self-employment tax estimates are supported/)).toBeTruthy();
  expect(screen.getByText(/no guarantee of accuracy/)).toBeTruthy();
});
