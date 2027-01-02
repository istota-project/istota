import { afterEach, expect, it, vi } from 'vitest';
import { postLinks } from './prose';

afterEach(() => {
  document.body.innerHTML = '';
});

function click(link: Element): MouseEvent {
  const event = new MouseEvent('click', { bubbles: true, cancelable: true });
  link.dispatchEvent(event);
  return event;
}

it('follows a link inside the post to its own copy of the place', () => {
  // The same post can be open over the list it came from.
  const post = '<a href="#fn-7-1">1</a><p id="fn-7-1" tabindex="-1">Note</p>';
  document.body.innerHTML = `<div>${post}</div><div>${post}</div>`;
  const reader = document.body.lastElementChild as HTMLElement;
  const note = reader.querySelector('p')!;
  note.scrollIntoView = vi.fn();
  postLinks(reader);

  const link = reader.querySelector('a')!;
  expect(click(link).defaultPrevented).toBe(true);
  expect(document.activeElement).toBe(note);
  expect(note.scrollIntoView).toHaveBeenCalled();
  expect(link.target).toBe('');
});

it('opens any other link beside the app', () => {
  document.body.innerHTML = '<div><a href="https://example.com/a#b">A</a></div>';
  const post = document.body.firstElementChild as HTMLElement;
  postLinks(post);
  const link = post.querySelector('a')!;
  link.addEventListener('click', (e) => e.preventDefault());
  click(link);
  expect(link.target).toBe('_blank');
});
