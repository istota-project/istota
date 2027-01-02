import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import ReadingBody from './ReadingBody.svelte';

afterEach(cleanup);

const bodies = () => [...document.querySelectorAll<HTMLElement>('.reading-body')];

describe('the quoted text', () => {
  it('opens and closes', async () => {
    render(ReadingBody, { props: { html: '<p>Hello Frank</p>', quoted: '<p>Hello Jill</p>' } });
    const fold = screen.getByText('Show quoted text').closest('details')!;
    expect(fold.open).toBe(false);
    expect(fold.contains(screen.getByText('Hello Jill'))).toBe(true);
    expect(fold.contains(screen.getByText('Hello Frank'))).toBe(false);

    await fireEvent.click(screen.getByText('Show quoted text'));
    expect(fold.open).toBe(true);
    await fireEvent.click(await screen.findByText('Hide quoted text'));
    expect(fold.open).toBe(false);
  });

  it('has no fold when there is none', () => {
    const { container } = render(ReadingBody, { props: { html: '<p>Hello Frank</p>' } });
    expect(container.querySelector('details')).toBeNull();
    expect(bodies()).toHaveLength(1);
  });
});

it('opens a link of the web beside the app, in the quoted text too', async () => {
  render(ReadingBody, {
    props: {
      html: '<p><a href="https://example.com/a"><em>one</em></a> <a href="mailto:jill@example.com">two</a></p>',
      quoted: '<p><a href="https://example.com/b">three</a></p>',
    },
  });
  // jsdom cannot follow a link, and says so.
  const preventDefault = (e: Event) => e.preventDefault();
  window.addEventListener('click', preventDefault);
  for (const name of ['one', 'two', 'three']) await fireEvent.click(screen.getByText(name));
  window.removeEventListener('click', preventDefault);
  const links = [...document.querySelectorAll('a')].map((a) => [a.target, a.rel]);
  const beside = ['_blank', 'noopener noreferrer'];
  expect(links).toEqual([beside, ['', ''], beside]);
});

it('says how it is shown to the sheet, and nothing unless asked', () => {
  render(ReadingBody, { props: { html: '<img alt="">' } });
  expect(bodies()[0].className.trim()).toBe('reading-body prose');
  cleanup();
  render(ReadingBody, {
    props: { html: 'a', quoted: 'b', view: 'text', compact: true, blockedPictures: true },
  });
  expect(bodies()).toHaveLength(2);
  for (const body of bodies()) expect(body).toHaveClass('text-view', 'compact', 'blocked-pictures');
});

it('hands each part to `media` and tells it when they leave', () => {
  const destroy = vi.fn();
  const media = vi.fn((_node: HTMLElement) => ({ destroy }));
  const { unmount } = render(ReadingBody, { props: { html: 'a', quoted: 'b', media } });
  expect(media.mock.calls.map(([node]) => node)).toEqual(bodies());
  unmount();
  expect(destroy).toHaveBeenCalledTimes(2);
});
