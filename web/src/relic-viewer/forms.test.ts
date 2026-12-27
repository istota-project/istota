/** What `src/istota/relics/storage.js` does for a relic's forms: the `submit` event its sandbox takes away, and the keyboard. */
import { readFileSync } from 'node:fs';
import { beforeAll, beforeEach, expect, it, vi } from 'vitest';

const submitted = vi.fn((event: SubmitEvent) => event.preventDefault());

beforeAll(() => {
  const source = readFileSync('../src/istota/relics/storage.js', 'utf-8');
  const script = document.createElement('script');
  script.textContent = `${source.slice(source.indexOf('(function')).trim()}([], 1000, 10);`;
  Object.defineProperty(document, 'currentScript', { value: { remove() {} }, configurable: true });
  window.eval(script.textContent);
});

beforeEach(() => {
  submitted.mockClear();
  document.body.innerHTML =
    '<form><input name="what"><button name="go" value="1">Add</button></form>';
  document.querySelector('form')!.addEventListener('submit', submitted);
});

const press = (key: string) =>
  document
    .querySelector('input')!
    .dispatchEvent(new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true }));

it('sends one event for a press on the button, and says which button', () => {
  document.querySelector('button')!.click();
  expect(submitted).toHaveBeenCalledOnce();
  expect(submitted.mock.calls[0][0].submitter).toBe(document.querySelector('button'));
});

it('sends none while a field is not valid, or for a button that is not for sending', () => {
  document.querySelector('input')!.required = true;
  document.querySelector('button')!.click();
  document.querySelector('input')!.required = false;
  document.querySelector('button')!.type = 'button';
  document.querySelector('button')!.click();
  expect(submitted).not.toHaveBeenCalled();
});

it('sends none when the page handled the press itself', () => {
  document.querySelector('button')!.addEventListener('click', (event) => event.preventDefault());
  document.querySelector('button')!.click();
  expect(submitted).not.toHaveBeenCalled();
});

it('takes Enter in a form with no button, and leaves the rest to the browser', () => {
  press('Enter');
  expect(submitted).not.toHaveBeenCalled();
  document.querySelector('button')!.remove();
  press('a');
  expect(submitted).not.toHaveBeenCalled();
  press('Enter');
  expect(submitted).toHaveBeenCalledOnce();
});

it('sends one for requestSubmit', () => {
  document.querySelector('form')!.requestSubmit();
  expect(submitted).toHaveBeenCalledOnce();
});

it('keeps the field being typed in on screen when the keyboard makes the page shorter', () => {
  const field = document.querySelector('input')!;
  field.scrollIntoView = vi.fn();
  window.dispatchEvent(new Event('resize'));
  expect(field.scrollIntoView).not.toHaveBeenCalled();
  field.focus();
  window.dispatchEvent(new Event('resize'));
  expect(field.scrollIntoView).toHaveBeenCalledExactlyOnceWith({ block: 'nearest' });
});
