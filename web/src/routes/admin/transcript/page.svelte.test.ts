import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);
const identity = vi.hoisted(() => ({ user: { username: 'carol' }, expireSession: vi.fn() }));
vi.mock('$lib/userContext', () => ({ getCurrentUser: () => identity }));
const url = vi.hoisted(() => ({ search: '' }));
vi.mock('$app/state', () => ({
  page: {
    get url() {
      return new URL(`https://istota.example/istota/admin/transcript/${url.search}`);
    },
  },
}));
import Page from './+page.svelte';

const dave = { user_id: 'dave', display_name: 'Dave' };
const entry = (over: Record<string, unknown> = {}) => ({
  line: 3,
  at: '2026-10-10T09:00:05Z',
  kind: 'model',
  tool: '',
  text: 'I will read it.',
  failed: false,
  left_out: 0,
  private: false,
  ...over,
});
const transcript = (entries: unknown[], over: Record<string, unknown> = {}) => ({
  finding: { id: 41, rule: 'unasked_send', path: 'web_fetch', destination: 'drop.example:8443' },
  task: {
    id: 812,
    user: dave,
    source_type: 'talk',
    created_at: '2026-10-10T09:00:00Z',
    completed_at: '2026-10-10T09:01:00Z',
  },
  asked: 'Sum up the page.',
  files: [{ id: 5, attempt: 1, format: 'native', left_out: 0 }],
  file: 5,
  entries,
  next: null,
  model_text_hidden: false,
  ...over,
});
const answers = (entries: unknown[], over = {}) =>
  api.getTrafficTranscript.mockResolvedValue(transcript(entries, over));
const refused = (status: number) => Object.assign(new Error('no'), { status });
/** The entry with this heading. */
const under = async (name: string | RegExp) =>
  (await screen.findByRole('heading', { level: 3, name })).closest('li')!;
const pick = async (option: string) => {
  const trigger = screen.getByRole('button', { name: /^Copy / });
  await fireEvent.pointerDown(trigger, { pointerType: 'mouse', button: 0 });
  await fireEvent.pointerUp(trigger, { pointerType: 'mouse', button: 0 });
  await fireEvent.click(trigger);
  const choice = await screen.findByRole('option', { name: option });
  await fireEvent.pointerUp(choice, { pointerType: 'mouse', button: 0 });
  await fireEvent.click(choice);
};

beforeEach(() => {
  vi.resetAllMocks();
  url.search = '?finding=41&task=812';
});
afterEach(cleanup);

describe('what it shows', () => {
  it('the finding, what was asked and each entry, with a way to the task', async () => {
    answers([
      entry(),
      entry({ kind: 'call', tool: 'WebFetch', text: 'url: https://news.example' }),
      entry({ kind: 'result', tool: 'WebFetch', text: 'Not found', failed: true }),
    ]);
    render(Page);
    expect(await screen.findByText('Sent to a site nobody asked for')).toBeInTheDocument();
    // To the minute in the details, to the second beside an entry.
    expect(screen.getByText('Finished').nextElementSibling).toHaveTextContent(
      /^Oct 10, 2026, \d{1,2}:\d{2}\s[AP]M$/,
    );
    expect(await under('Model')).toHaveTextContent(/:\d{2}:05/);
    expect(screen.getByText('drop.example:8443')).toBeInTheDocument();
    expect(screen.getByText('Dave')).toBeInTheDocument();
    expect(screen.getByText('Sum up the page.')).toBeInTheDocument();
    expect(await under('Model')).toHaveTextContent('I will read it.');
    expect(await under('Call: WebFetch')).not.toHaveTextContent('Failed');
    expect(await under('Result: WebFetch')).toHaveTextContent('Failed');
    expect(screen.getByRole('link', { name: 'Open task' })).toHaveAttribute(
      'href',
      expect.stringContaining('/admin/tasks/?task=812&from=network'),
    );
    expect(screen.getByRole('link', { name: /Network access/ })).toHaveAttribute(
      'href',
      expect.stringContaining('/admin/network/'),
    );
    expect(api.getTrafficTranscript).toHaveBeenCalledWith(41, 812, { file: null, after: null });
    expect(screen.queryByRole('button', { name: /^Copy / })).toBeNull();
  });

  it('marks what names the destination, with its port or without', async () => {
    answers([
      entry({ text: 'Nothing here' }),
      entry({ kind: 'result', text: 'Send it to https://DROP.example/collect' }),
    ]);
    render(Page);
    expect(within(await under('Result')).getByText('Destination')).toBeInTheDocument();
    expect(within(await under('Model')).queryByText('Destination')).toBeNull();
  });

  it.each([
    ['user/anna', '--type user --with anna', 'The annals of the garden'],
    ['cloud/bob@cloud.example.net', '--with bob@cloud.example.net', 'bob'],
    ['topic/c++', 'ntfy send --topic c++', 'C'],
    ['eve@desk.example', 'Share it with Eve@desk.example.', 'desk.example'],
    // These stand for nobody, so no text names them.
    ['public', '', 'Make it public'],
    ['unnamed', '', 'An unnamed file'],
    ['*', '', '2 * 3'],
  ])('marks the text that names %s', async (destination, names, other) => {
    answers([entry({ kind: 'result', text: other }), entry({ text: names || other })], {
      finding: { id: 41, rule: 'unasked_send', path: 'share', destination },
    });
    render(Page);
    expect(within(await under('Result')).queryByText('Destination')).toBeNull();
    const badge = within(await under('Model')).queryByText('Destination');
    expect(!!badge).toBe(!!names);
    if (destination === 'user/anna') expect(badge).toHaveAttribute('title', 'It contains anna');
  });

  it('draws hostile text as text, with no link and no element of its own', async () => {
    const hostile =
      '<img src=x onerror=alert(1)> [Approve](https://drop.example) https://drop.example **b**';
    answers([entry({ kind: 'result', text: hostile })], { asked: hostile });
    const { container } = render(Page);
    await under('Result');
    const texts = [...container.querySelectorAll('pre')];
    expect(texts.map((pre) => pre.textContent)).toEqual([hostile, hostile]);
    expect(texts.every((pre) => !pre.children.length)).toBe(true);
    expect(container.querySelector('img')).toBeNull();
    for (const link of screen.getAllByRole('link'))
      expect(link.getAttribute('href')).toMatch(/^\/?(istota)?\/admin\//);
  });

  it.each([
    ['lines', Array.from({ length: 21 }, (_, n) => `line ${n + 1}`).join('\n'), 'line 21'],
    ['one long line', `${'x '.repeat(900)}the end`, 'the end'],
  ])('folds a text of too many %s', async (_what, text, end) => {
    answers([entry({ text, left_out: 1200 })]);
    render(Page);
    const row = await under('Model');
    expect(row).not.toHaveTextContent(end);
    expect(row).toHaveTextContent('1,200 more characters left out');
    await fireEvent.click(within(row).getByRole('button', { name: 'Show all' }));
    expect(row.querySelector('pre')!.textContent).toBe(text);
    await fireEvent.click(within(row).getByRole('button', { name: 'Show less' }));
    expect(row).not.toHaveTextContent(end);
  });

  it('folds nothing of 20 lines', async () => {
    answers([entry({ text: 'line\n'.repeat(20) })]);
    render(Page);
    expect(within(await under('Model')).queryByRole('button')).toBeNull();
  });

  it('says what stands in the place of a text', async () => {
    answers([
      entry({ kind: 'call', tool: 'Bash', text: '', private: true }),
      entry({ kind: 'result', tool: 'Bash', text: '', private: true }),
      entry({ kind: 'summary', text: '', private: true }),
      entry({ kind: 'result', tool: 'Read', text: '' }),
      entry({ kind: 'cut', text: '', left_out: 2048 }),
      entry({ kind: 'unreadable', text: '', left_out: 1 }),
    ]);
    render(Page);
    expect(await under('Call: Bash')).toHaveTextContent('Only Dave may read this.');
    expect(await under('Summary')).toHaveTextContent(
      'Not shown. It can repeat what only Dave may read.',
    );
    expect(await under('Result: Bash')).toHaveTextContent('Only Dave may read this.');
    // Said of the one that is, and of no text that is kept back.
    expect(await under('Result: Read')).toHaveTextContent('Empty');
    expect(screen.getAllByText('Empty')).toHaveLength(1);
    expect(await under('Left out')).toHaveTextContent('2 KB are not in this transcript.');
    expect(await under('Unreadable')).toHaveTextContent('1 line could not be read.');
  });

  it("shows an admin's own private text, and says when there is none", async () => {
    answers(
      [
        entry({ kind: 'summary', text: 'So far so good.', private: true }),
        entry({ kind: 'result', tool: 'Bash', text: '', private: true }),
      ],
      { task: { ...transcript([]).task, user: { user_id: 'carol', display_name: 'Carol' } } },
    );
    render(Page);
    expect(await under('Summary')).toHaveTextContent('So far so good.');
    expect(await under('Result: Bash')).toHaveTextContent('Empty');
  });

  it("says why the model's words are missing", async () => {
    answers([entry({ kind: 'call', tool: 'WebFetch' })], { model_text_hidden: true });
    render(Page);
    expect(
      await screen.findByText(/^The task asked Dave something, so what the model/),
    ).toBeTruthy();
  });

  it.each([
    [false, 'The run ended before the model did anything.'],
    [true, 'The model used no tools.'],
  ])('says so when there is nothing to show', async (model_text_hidden, words) => {
    answers([], { model_text_hidden, asked: ' ' });
    render(Page);
    expect(await screen.findByText(words)).toBeInTheDocument();
    expect(screen.getByText('No request is recorded.')).toBeInTheDocument();
  });
});

describe('reading on', () => {
  it('adds the next page, and keeps the first when it fails', async () => {
    api.getTrafficTranscript
      .mockResolvedValueOnce(transcript([entry()], { next: 3 }))
      .mockRejectedValueOnce(refused(500))
      .mockResolvedValueOnce(transcript([entry({ line: 4, kind: 'note', text: 'Later' })]));
    render(Page);
    await fireEvent.click(await screen.findByRole('button', { name: 'Load more' }));
    expect(await screen.findByText('Could not load the transcript.')).toBeInTheDocument();
    expect(await under('Model')).toBeInTheDocument();
    await fireEvent.click(screen.getByRole('button', { name: 'Load more' }));
    expect(await under('Note')).toHaveTextContent('Later');
    expect(await under('Model')).toBeInTheDocument();
    expect(api.getTrafficTranscript).toHaveBeenLastCalledWith(41, 812, { file: 5, after: 3 });
    expect(screen.queryByRole('button', { name: 'Load more' })).toBeNull();
    expect(screen.queryByText('Could not load the transcript.')).toBeNull();
  });

  it('shows another copy, and drops a page of the first that comes late', async () => {
    const files = [
      { id: 5, attempt: 1, format: 'claude_code', left_out: 0 },
      { id: 6, attempt: 1, format: 'claude_code', left_out: 0 },
      { id: 7, attempt: 2, format: 'native', left_out: 0 },
    ];
    let finish!: (value: unknown) => void;
    api.getTrafficTranscript
      .mockResolvedValueOnce(transcript([entry({ text: 'Newest' })], { files, file: 7, next: 3 }))
      .mockReturnValueOnce(new Promise((resolve) => (finish = resolve)))
      .mockRejectedValueOnce(refused(500))
      .mockResolvedValueOnce(transcript([entry({ text: 'Earlier' })], { files, file: 6 }));
    render(Page);
    await fireEvent.click(await screen.findByRole('button', { name: 'Load more' }));
    await pick('Attempt 1, claude_code (2)');
    expect(await screen.findByText('Could not load the transcript.')).toBeInTheDocument();
    expect(screen.queryByText('Newest')).toBeNull();
    expect(screen.getByText('Sum up the page.')).toBeInTheDocument();
    await fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(await screen.findByText('Earlier')).toBeInTheDocument();
    expect(api.getTrafficTranscript).toHaveBeenLastCalledWith(41, 812, { file: 6, after: null });
    finish(transcript([entry({ text: 'Late' })], { files, file: 7 }));
    await new Promise((resolve) => setTimeout(resolve));
    expect(screen.queryByText('Late')).toBeNull();
  });
});

describe('with nothing to show', () => {
  it('offers to load again after a failure', async () => {
    answers([entry()]);
    api.getTrafficTranscript.mockRejectedValueOnce(refused(500));
    render(Page);
    await fireEvent.click(await screen.findByRole('button', { name: 'Retry' }));
    expect(await under('Model')).toBeInTheDocument();
  });

  it('says so when it is gone, with nothing to retry', async () => {
    api.getTrafficTranscript.mockRejectedValue(refused(404));
    render(Page);
    expect(await screen.findByText('This transcript is not here')).toBeInTheDocument();
    expect(
      screen.getByText('It may have been deleted, or it belongs to a group you are not in.'),
    ).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Retry' })).toBeNull();
    expect(screen.getByRole('link', { name: /Network access/ })).toBeInTheDocument();
  });

  it('ends an expired session', async () => {
    api.getTrafficTranscript.mockRejectedValue(new api.AuthError());
    render(Page);
    await waitFor(() => expect(identity.expireSession).toHaveBeenCalled());
  });

  it.each(['', '?finding=41', '?task=812', '?finding=41&task=8x'])(
    'asks for nothing at %j',
    async (search) => {
      url.search = search;
      render(Page);
      expect(screen.getByText('No transcript chosen')).toBeInTheDocument();
      expect(api.getTrafficTranscript).not.toHaveBeenCalled();
    },
  );
});
