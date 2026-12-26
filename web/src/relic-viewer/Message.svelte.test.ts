import { afterEach, describe, expect, it } from 'vitest';
import { cleanup, render, screen } from '@testing-library/svelte';
import Message from './Message.svelte';
import { readView } from './view';

afterEach(cleanup);

describe('a page with no frame', () => {
  it('sends anybody who may not open it to sign in', () => {
    render(Message, {
      view: { state: 'refused', bot_name: 'Istota', sign_in: '/istota/login?next=relic-1' },
    });
    expect(screen.getByRole('heading')).toHaveTextContent('This opens only for its owner');
    expect(screen.getByRole('link', { name: 'Sign in' })).toHaveAttribute(
      'href',
      '/istota/login?next=relic-1',
    );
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
