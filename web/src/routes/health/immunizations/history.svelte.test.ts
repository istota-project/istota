import { readFileSync } from 'node:fs';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, cleanup, fireEvent, screen, waitFor, within } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import type { Immunization } from '$lib/api';
import { formatDate } from '@minot/ui/dateFormat';
import { readLayer } from '$lib/styles/cascade';

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);

import Page from './+page.svelte';

const dose: Immunization = {
  id: 17,
  name: 'Pneumococcal conjugate vaccine (20-valent)',
  date_given: '2026-09-12',
  product_name: null,
  manufacturer: null,
  dose_label: null,
  lot_number: null,
  route: null,
  site: null,
  administered_by: null,
  facility: null,
  encounter_id: null,
  cvx_code: null,
  notes: null,
  source: 'manual',
};

// jsdom has no layout, media-query or container-query evaluation. Apply the
// real rules for each width here — the table family's (minot's table.css, whose
// card layout this page uses) and the page's own; browser preview checks the
// resulting geometry. `width` stands in for both the viewport and the
// history table's own box, and a container query in rem is read at 16px.
let pageStyle: HTMLStyleElement;
function useStylesAt(width: number) {
  const styleOf = (path: string) =>
    readFileSync(path, 'utf8').split('<style>')[1].split('</style>')[0];
  const css = [readLayer('table'), styleOf('src/routes/health/+layout.svelte')]
    .join('\n')
    .replace(/:global\(([^)]+)\)/g, '$1')
    .replace(
      /@container \(max-width: ([\d.]+)rem\)/g,
      (_, rem) => `@media (max-width: ${rem * 16}px)`,
    )
    .replace(
      /@container \(width > ([\d.]+)rem\)/g,
      (_, rem) => `@media (min-width: ${rem * 16 + 1}px)`,
    );
  const sheet = new CSSStyleSheet();
  sheet.replaceSync(css);
  let active = '';
  for (const rule of sheet.cssRules) {
    if (rule instanceof CSSMediaRule) {
      const max = rule.conditionText.match(/max-width:\s*(\d+)px/);
      const min = rule.conditionText.match(/min-width:\s*(\d+)px/);
      if (!max && !min) throw new Error(`Unhandled media query: ${rule.conditionText}`);
      if ((max && width <= Number(max[1])) || (min && width >= Number(min[1]))) {
        active += Array.from(rule.cssRules, (child) => child.cssText).join('\n');
      }
    } else {
      active += rule.cssText;
    }
  }
  pageStyle = document.createElement('style');
  pageStyle.textContent = active;
  document.head.append(pageStyle);
}

beforeEach(() => {
  vi.clearAllMocks();
  api.getImmunizationCoverage.mockResolvedValue({ coverage: [], other: [] });
  api.listImmunizations.mockResolvedValue({ immunizations: [dose] });
  api.listImmunizationRefs.mockResolvedValue({ refs: [] });
});

afterEach(() => {
  cleanup();
  document.querySelectorAll('.health-frame').forEach((element) => element.remove());
  pageStyle?.remove();
});

function mountPage() {
  const target = document.createElement('div');
  target.className = 'health-frame';
  document.body.append(target);
  render(Page, { target });
}

async function historyRow() {
  const link = await screen.findByRole('link', { name: dose.name });
  return link.closest('tr')!;
}

describe('immunization history layout', () => {
  it('puts the vaccine and date in a stacked phone row without empty placeholders', async () => {
    useStylesAt(390);
    mountPage();
    const row = await historyRow();
    expect(row.textContent).not.toContain('—');
    const name = row.querySelector('td.cell-primary')!;
    const caption = name.querySelector('.card-only')!;
    expect(caption.textContent?.trim()).toBe(formatDate(dose.date_given));
    expect(getComputedStyle(caption).display).not.toBe('none');
    expect(getComputedStyle(row).display).toBe('flex');
    // The name and the kebab are all that is left of the columns.
    const shown = [...row.querySelectorAll('td')].filter(
      (cell) => getComputedStyle(cell).display !== 'none',
    );
    expect(shown).toEqual([name, row.querySelector('td.col-actions')]);
    expect(within(row).getAllByRole('button', { name: 'Immunization actions' })).toHaveLength(1);
  });

  it('keeps the columns on a desktop', async () => {
    useStylesAt(1024);
    mountPage();
    const row = await historyRow();
    for (const cell of row.querySelectorAll('td')) {
      expect(getComputedStyle(cell).display).toBe('table-cell');
    }
    expect(getComputedStyle(row.querySelector('.card-only')!).display).toBe('none');
  });

  it('gives the populated details on one line under the name', async () => {
    api.listImmunizations.mockResolvedValue({
      immunizations: [
        {
          ...dose,
          product_name: 'Example vaccine',
          dose_label: 'Booster',
          facility: 'Example clinic',
        },
      ],
    });
    mountPage();
    const row = await historyRow();
    expect(row.querySelector('.card-only')).toHaveTextContent(
      `${formatDate(dose.date_given)} · Example vaccine · Booster · Example clinic`,
    );
  });
});

describe('immunization history', () => {
  it('filters the loaded doses as you type, with no request', async () => {
    api.listImmunizations.mockResolvedValue({
      immunizations: [dose, { ...dose, id: 18, name: 'Tetanus' }],
    });
    mountPage();
    await historyRow();
    const calls = api.listImmunizations.mock.calls.length;
    const filter = screen.getByLabelText('Filter history');
    await fireEvent.input(filter, { target: { value: 'tet' } });
    expect(await screen.findByRole('link', { name: 'Tetanus' })).toBeTruthy();
    expect(screen.queryByRole('link', { name: dose.name })).toBeNull();
    await fireEvent.input(filter, { target: { value: 'nothing' } });
    expect(await screen.findByText('No doses match this filter.')).toBeTruthy();
    expect(api.listImmunizations).toHaveBeenCalledTimes(calls);
  });

  it('edits a dose in a dialog and reloads', async () => {
    api.updateImmunization.mockResolvedValue({ status: 'ok' });
    mountPage();
    await historyRow();
    await fireEvent.click(screen.getByRole('button', { name: 'Immunization actions' }));
    await fireEvent.click(await screen.findByRole('menuitem', { name: 'Edit' }));
    const dialog = await screen.findByRole('dialog');
    await fireEvent.input(within(dialog).getByLabelText('Facility'), {
      target: { value: 'Example clinic' },
    });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    await waitFor(() =>
      expect(api.updateImmunization).toHaveBeenCalledWith(17, { facility: 'Example clinic' }),
    );
    await waitFor(() => expect(api.listImmunizations).toHaveBeenCalledTimes(2));
  });

  it('shows a failed delete in its dialog', async () => {
    api.deleteImmunization.mockRejectedValue(new Error('not found'));
    mountPage();
    await historyRow();
    await fireEvent.click(screen.getByRole('button', { name: 'Immunization actions' }));
    await fireEvent.click(await screen.findByRole('menuitem', { name: 'Delete' }));
    const dialog = await screen.findByRole('dialog');
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Delete' }));
    expect(await within(dialog).findByText('not found')).toBeTruthy();
  });
});
