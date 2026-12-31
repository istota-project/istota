import { describe, it, expect, afterEach, vi } from 'vitest';
import { render, cleanup, fireEvent } from '@testing-library/svelte';
import type { ApprovalOutcome } from '$lib/api';
import ConfirmationCard from './ConfirmationCard.svelte';

afterEach(cleanup);

const ACTION = 'Email the club to end the membership';
const card = (c: HTMLElement) => c.querySelector<HTMLElement>('.confirm-card')!;
const foot = (c: HTMLElement) =>
  c.querySelector<HTMLElement>('.confirm-foot')!.textContent!.replace(/\s+/g, ' ').trim();

describe('an open question', () => {
  it('offers both answers and disables them while one is in flight', async () => {
    const onConfirm = vi.fn();
    const onReject = vi.fn();
    const { getByText, rerender } = render(ConfirmationCard, { onConfirm, onReject });

    await fireEvent.click(getByText('Approve'));
    expect(onConfirm).toHaveBeenCalledOnce();
    await fireEvent.click(getByText('Decline'));
    expect(onReject).toHaveBeenCalledOnce();

    await rerender({ onConfirm, onReject, busy: true });
    for (const label of ['Approve', 'Decline'])
      expect((getByText(label).closest('button') as HTMLButtonElement).disabled).toBe(true);
  });

  it('offers nothing to a reader who cannot answer it', () => {
    const { container } = render(ConfirmationCard, { open: false });
    expect(card(container).querySelector('button')).toBeNull();
    expect(foot(container)).toBe('Waiting for an answer.');
  });
});

describe('an answered question', () => {
  it.each<[ApprovalOutcome, string]>([
    ['approved', 'Approved'],
    ['declined', 'Declined'],
    ['expired', 'Expired Nobody answered in time.'],
    ['superseded', 'Not answered A newer message or question took its place.'],
    ['closed', 'Not approved'],
  ])('%s keeps what was asked and says how it ended', (outcome, says) => {
    const { container } = render(ConfirmationCard, { approvalAction: ACTION, outcome });
    expect(card(container).classList).toContain(outcome);
    expect(card(container).querySelector('.confirm-action')?.textContent).toBe(ACTION);
    expect(foot(container)).toBe(says);
    expect(card(container).querySelector('button')).toBeNull();
  });

  it('puts the time beside the choice', () => {
    const { container } = render(ConfirmationCard, {
      outcome: 'approved',
      answeredAt: '2026-10-04T10:00:00Z',
    });
    expect(container.querySelector('.confirm-outcome + time')).not.toBeNull();
  });

  it('is announced from the line that changed', async () => {
    const { container, rerender } = render(ConfirmationCard, { approvalAction: ACTION });
    const line = container.querySelector('[role="status"]');
    await rerender({ approvalAction: ACTION, outcome: 'declined' });
    expect(container.querySelector('[role="status"]')).toBe(line);
    expect(line!.textContent).toContain('Declined');
  });
});
