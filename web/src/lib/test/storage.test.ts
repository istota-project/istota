import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
});
afterEach(() => vi.restoreAllMocks());

// The storage `vitest-setup.ts` installs. A spy that nothing calls leaves the
// test around it green against any code, so both ways of mocking are held here.
describe.each(['localStorage', 'sessionStorage'] as const)('%s in a test', (name) => {
  const storage = globalThis[name];

  it('is the global `Storage`, and holds strings', () => {
    expect(storage).toBeInstanceOf(Storage);
    expect(window[name]).toBe(storage);
    storage.setItem('n', 1 as unknown as string);
    expect(storage.getItem('n')).toBe('1');
    expect([storage.length, storage.key(0), storage.key(1)]).toEqual([1, 'n', null]);
    storage.removeItem('n');
    expect(storage.getItem('n')).toBeNull();
  });

  it.each([
    ['the object', () => storage],
    ['the prototype', () => Storage.prototype],
  ])('calls a mock put on %s, and only until it is restored', (_, target) => {
    const spy = vi.spyOn(target(), 'setItem').mockImplementation(() => {
      throw new Error('refused');
    });
    expect(() => storage.setItem('k', 'v')).toThrow('refused');
    expect(spy).toHaveBeenCalledOnce();
    spy.mockRestore();
    storage.setItem('k', 'v');
    expect(storage.getItem('k')).toBe('v');
  });
});

it('keeps the two apart', () => {
  localStorage.setItem('k', 'local');
  expect(sessionStorage.getItem('k')).toBeNull();
});
