import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import ViewFilters from './ViewFilters.svelte';

afterEach(cleanup);

const href = (view: string) => `/istota/chat/?view=${view}`;

describe('ViewFilters', () => {
  it('links each view to its URL and marks the current one', () => {
    render(ViewFilters, { current: 'unread', href, onselect: () => {}, unread: 3 });
    const unread = screen.getByRole('link', { name: /^Unread/ });
    expect(unread).toHaveAttribute('href', '/istota/chat/?view=unread');
    expect(unread).toHaveAttribute('aria-current', 'page');
    expect(screen.getByRole('link', { name: 'All' })).not.toHaveAttribute('aria-current');
  });

  it('applies a plain click in place instead of navigating', async () => {
    const onselect = vi.fn();
    render(ViewFilters, { current: null, href, onselect });
    const event = new MouseEvent('click', { bubbles: true, cancelable: true, button: 0 });
    await fireEvent(screen.getByRole('link', { name: 'Starred' }), event);
    expect(onselect).toHaveBeenCalledWith('starred');
    expect(event.defaultPrevented).toBe(true);
  });

  it('leaves a modified click to the browser, so the view opens in a new tab', async () => {
    const onselect = vi.fn();
    render(ViewFilters, { current: null, href, onselect });
    const event = new MouseEvent('click', { bubbles: true, cancelable: true, metaKey: true });
    await fireEvent(screen.getByRole('link', { name: 'All' }), event);
    expect(onselect).not.toHaveBeenCalled();
    expect(event.defaultPrevented).toBe(false);
  });

  it('has an Archived entry, last and with its count, only where the page gives one', async () => {
    const names = () => screen.getAllByRole('link').map((a) => a.textContent?.trim() ?? '');
    render(ViewFilters, { current: null, href, onselect: () => {} });
    expect(names().some((name) => name.startsWith('Archived'))).toBe(false);
    cleanup();

    const onselect = vi.fn();
    render(ViewFilters, { current: 'archived', href, onselect, archived: 2 });
    const entry = screen.getByRole('link', { name: /^Archived/ });
    expect(names().at(-1)).toMatch(/^Archived/);
    expect(entry).toHaveAttribute('href', '/istota/chat/?view=archived');
    expect(entry).toHaveAttribute('aria-current', 'page');
    expect(entry.querySelector('[title="2 archived"]')).toHaveTextContent('2');
    await fireEvent.click(entry);
    expect(onselect).toHaveBeenCalledWith('archived');
  });

  it('keeps the Archived entry when nothing is archived', () => {
    render(ViewFilters, { current: null, href, onselect: () => {}, archived: 0 });
    expect(screen.getByRole('link', { name: 'Archived' })).toBeInTheDocument();
  });
});
