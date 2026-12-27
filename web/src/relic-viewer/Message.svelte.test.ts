import { afterEach, describe, expect, it } from 'vitest';
import { cleanup, render, screen } from '@testing-library/svelte';
import Message from './Message.svelte';
import { forgetLaunchKey, readView } from './view';

afterEach(cleanup);

describe('a page with no frame', () => {
  it('sends anybody who may not open it to sign in, and says what else can help', () => {
    render(Message, {
      view: { state: 'refused', bot_name: 'Istota', sign_in: '/istota/login?next=relic-1' },
    });
    expect(screen.getByRole('heading')).toHaveTextContent('You can’t open this page');
    expect(screen.getByRole('link', { name: 'Sign in' })).toHaveAttribute(
      'href',
      '/istota/login?next=relic-1',
    );
    const text = document.body.textContent;
    expect(text).toMatch(/yours or was shared with you/);
    expect(text).toMatch(/signed in already/);
    expect(text).toMatch(/ask Istota for a link/);
  });

  it('says why an old browser does not open it', () => {
    render(Message, { view: { state: 'old_browser', bot_name: 'Istota' } });
    expect(screen.getByRole('heading')).toHaveTextContent('This browser can’t open this page');
    expect(screen.queryByRole('link')).toBeNull();
  });

  it('says that a page whose file is gone has to be saved again', () => {
    render(Message, { view: { state: 'missing', bot_name: 'Zoe' } });
    expect(screen.getByText(/Ask Zoe/)).toBeInTheDocument();
  });
});

describe('the way back', () => {
  it('is offered where the window has none', () => {
    const back = '/istota/files?view=relics';
    render(Message, { view: { state: 'missing', bot_name: 'Zoe' }, back });
    expect(screen.getByRole('link', { name: 'Back to Zoe' })).toHaveAttribute('href', back);
  });
});

describe('a link that opens nothing', () => {
  it('says nothing of why, and offers no way in', () => {
    render(Message, { view: { state: 'ended', bot_name: 'Zoe' } });
    expect(screen.getByRole('heading')).toHaveTextContent('This link opens nothing');
    expect(screen.queryByRole('link')).toBeNull();
    expect(document.body.textContent).toMatch(/may no longer be shared/);
  });
});

describe('the launch key', () => {
  it('leaves the address, and going back does not bring it back', () => {
    history.pushState(null, '', '/istota/relics/0123456789abcdef/?k=secret-key');
    const entries = history.length;
    forgetLaunchKey();
    expect(location.href).toBe(`${location.origin}/istota/relics/0123456789abcdef/`);
    expect(history.length).toBe(entries);
  });
});

describe('the view the server wrote', () => {
  const main = (view?: string) => {
    const element = document.createElement('main');
    if (view !== undefined) element.dataset.view = view;
    return element;
  };

  it('is read as it is', () => {
    const view = { state: 'missing', bot_name: '</main><script>' };
    expect(readView(main(JSON.stringify(view)))).toEqual(view);
  });

  it('is an error when it is not there', () => {
    expect(() => readView(main())).toThrow();
  });
});
