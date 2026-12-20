/**
 * A scheduled job's approval link, signed out (`routes/(public)/secret`, #1336).
 *
 * The page reads the token from its address, asks what the link is (the lookup,
 * answered here as a live `job_approval` link), asks the job approval view, and
 * answers Approve all or Deny all with the token, the action, the set digest the
 * view handed out and the view's CSRF token. The page is the confirmation: it
 * shows the job, its schedule, every entry, the unbounded-skill warning, the
 * reach and the whole text before either button. The server's JSON is the
 * boundary, so `fetch` is the one thing mocked. Named without the `+` for the
 * reason `layout.svelte.test.ts` gives.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, cleanup, screen, fireEvent, waitFor } from '@testing-library/svelte';
import { page } from '../../../../vitest-stubs/app-state.svelte';
import Page from './+page.svelte';
import { entryLabel } from '$lib/settings/jobState';

const TOKEN = 'tok-job';
const LOOKUP = '/public/api/secret-link';
const VIEW = '/public/api/job-approval';

const TEXT = {
  prompt: 'Check the release pages and tell me about new versions.',
  command: '',
  skill: '',
  skill_args: '',
  publish_shared_kv: '',
  send_mail: '',
  precheck: '',
  mail_posture: '',
  hidden_characters: false,
  publish_shared_kv_trusted: false,
  mail_posture_effective: 'owner',
  mail_posture_default: 'owner',
};

const JOB = {
  job_id: 34,
  name: 'release-watch',
  cron: '0 9 * * 1',
  next_run_at: '2026-12-21T09:00:00Z',
  entries: ['github.com', 'open', 'pypi.org', 'skill:browse'],
  job: TEXT,
  unbounded: ['browse'],
  reach: 'open',
  set_digest: 'a'.repeat(64),
  signed_in: false,
};

interface Call {
  url: string;
  init: RequestInit;
}
let calls: Call[] = [];

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

type Reply = [number, unknown];

const LIVE: Reply = [
  200,
  { state: 'live', intent: 'job_approval', bot_name: 'Ada', mark: null, csrf: 'csrf-0' },
];

function pending(job: unknown = JOB, extra: Record<string, unknown> = {}): Reply {
  return [
    200,
    {
      state: 'pending',
      bot_name: 'Ada',
      mark: null,
      csrf: 'csrf-1',
      job_approval: job,
      expires: 'Mon 21 Dec, 08:00 UTC',
      ...extra,
    },
  ];
}

function viewState(status: number, state: string, extra: Record<string, unknown> = {}): Reply {
  return [status, { state, bot_name: 'Ada', mark: null, csrf: 'csrf-1', ...extra }];
}

/** The server: the lookup answers live, each GET the next of `views`, each POST the next of `answers`. */
function serve(views: Reply[], answers: Reply[] = []) {
  calls = [];
  const viewQueue = [...views];
  const answerQueue = [...answers];
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, init: RequestInit = {}) => {
      if (url.startsWith(LOOKUP)) return json(...LIVE);
      calls.push({ url, init });
      if ((init.method ?? 'GET') === 'GET') {
        const next = viewQueue.length > 1 ? viewQueue.shift()! : viewQueue[0];
        return json(...next);
      }
      return json(...(answerQueue.shift() ?? [500, { state: 'error' }]));
    }),
  );
}

function posts(): Call[] {
  return calls.filter((c) => c.init.method === 'POST');
}

function heading() {
  return screen.getByRole('heading', { level: 1 }).textContent?.trim();
}

function button(name: string | RegExp) {
  return screen.getByRole('button', { name });
}

async function loaded() {
  await screen.findByText('release-watch');
}

beforeEach(() => {
  page.url = new URL(`http://localhost/secret?token=${TOKEN}`);
  document.title = '';
  document.documentElement.lang = 'en';
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('a pending job', () => {
  it('asks the job approval view with the token from its address', async () => {
    serve([pending()]);
    render(Page);
    await loaded();
    expect(calls[0].url).toBe(`${VIEW}?token=${TOKEN}`);
    expect(calls[0].init.method).toBe('GET');
  });

  it('shows the name, the schedule, every entry, the warnings and the whole text', async () => {
    serve([pending()]);
    const { container } = render(Page);
    await loaded();
    const text = container.textContent ?? '';
    expect(heading()).toBe('A scheduled job asks for network access');
    expect(document.title).toBe('A scheduled job asks for network access · Ada');
    expect(text).toContain('0 9 * * 1');
    const items = [...container.querySelectorAll('.entries li')].map((li) =>
      li.textContent?.trim(),
    );
    // A reach first, then skills, then hosts, each kind marked.
    expect(items.map((item) => item?.replace(/\s+/g, ' '))).toEqual([
      'Full access',
      'Skill browse',
      'Host github.com',
      'Host pypi.org',
    ]);
    expect(text).toContain('With browse, it can send what it holds to any host');
    expect(text).toContain('Full access is unbounded.');
    expect(text).toContain('Check the release pages and tell me about new versions.');
    expect(text).toContain('This link works once, until Mon 21 Dec, 08:00 UTC.');
    expect(screen.queryByRole('link', { name: /in Settings/ })).toBeNull();
  });

  it('sets the prompt apart from the entries, as prose under its own label', async () => {
    serve([pending({ ...JOB, job: { ...TEXT, command: 'ls -la' } })]);
    const { container } = render(Page);
    await loaded();
    const prompt = screen.getByText('Check the release pages and tell me about new versions.');
    expect(prompt.tagName).not.toBe('PRE');
    expect(prompt.closest('.job-block')?.textContent).toContain('Prompt');
    const command = screen.getByText('ls -la');
    expect(command.tagName).toBe('PRE');
    expect(command.closest('.job-block')?.textContent).toContain('Command');
    expect(container.querySelector('.entries .job-block')).toBeNull();
  });

  it('names a raised reach as Settings does', async () => {
    serve([pending()]);
    const { container } = render(Page);
    await loaded();
    const items = [...container.querySelectorAll('.entries li')].map((li) =>
      li.textContent?.trim(),
    );
    expect(items[0]).toBe(entryLabel('open'));
  });

  it('describes public access, and spells out what a browser would not draw', async () => {
    serve([
      pending({
        ...JOB,
        entries: ['public'],
        unbounded: [],
        reach: 'public',
        job: { ...TEXT, prompt: 'check\\u{200b}releases', hidden_characters: true },
      }),
    ]);
    const { container } = render(Page);
    await loaded();
    const text = container.textContent ?? '';
    expect(text).toContain('With public access it runs with open web and nothing private');
    expect(text).not.toContain('Full access is unbounded.');
    expect(text).not.toContain('it can send what it holds to any host');
    expect(text).toContain('characters a browser does not draw');
    expect(text).toContain('check\\u{200b}releases');
  });

  it('shows hosts alone with no warning', async () => {
    serve([pending({ ...JOB, entries: ['github.com'], unbounded: [], reach: null })]);
    const { container } = render(Page);
    await loaded();
    const text = container.textContent ?? '';
    expect(text).not.toContain('unbounded');
    expect(text).not.toContain('public access');
  });

  it('renders what the server sent as text, never as markup', async () => {
    serve([
      pending({ ...JOB, name: '<b>x</b>', job: { ...TEXT, prompt: '<img src=x onerror=1>' } }),
    ]);
    const { container } = render(Page);
    await screen.findByText('<b>x</b>');
    expect(container.querySelector('img[src="x"]')).toBeNull();
    expect(container.querySelector('b')).toBeNull();
  });

  it('links a signed-in reader to the job in Settings', async () => {
    serve([pending({ ...JOB, signed_in: true })]);
    render(Page);
    await loaded();
    expect(
      screen
        .getByRole('link', { name: 'Decide each request on its own in Settings' })
        .getAttribute('href'),
    ).toBe('/settings/jobs?job=34');
  });

  it('offers Approve all as the danger action and Deny all beside it', async () => {
    serve([pending()]);
    render(Page);
    await loaded();
    expect(button('Approve all').className).toContain('danger');
    expect(button('Deny all').className).toContain('secondary');
  });
});

describe('answering', () => {
  it('approves with the token, the set digest and the CSRF token, then says so', async () => {
    serve([pending()], [[200, { state: 'approved', bot_name: 'Ada' }]]);
    render(Page);
    await loaded();
    await fireEvent.click(button('Approve all'));
    await waitFor(() => expect(heading()).toBe('Network access approved'));
    const [post] = posts();
    expect(post.url).toBe(VIEW);
    expect(JSON.parse(post.init.body as string)).toEqual({
      token: TOKEN,
      action: 'approve',
      set_digest: 'a'.repeat(64),
    });
    expect((post.init.headers as Record<string, string>)['X-CSRF-Token']).toBe('csrf-1');
    expect(document.body.textContent).toContain('“release-watch” may now use what it asked for.');
  });

  it('denies, and says nothing was approved', async () => {
    serve([pending()], [[200, { state: 'denied', bot_name: 'Ada' }]]);
    render(Page);
    await loaded();
    await fireEvent.click(button('Deny all'));
    await waitFor(() => expect(heading()).toBe('Requests denied'));
    expect(JSON.parse(posts()[0].init.body as string).action).toBe('deny');
  });

  it('sends a changed job to Settings, with nothing to read again', async () => {
    serve([pending()], [viewState(409, 'changed')]);
    render(Page);
    await loaded();
    await fireEvent.click(button('Approve all'));
    await waitFor(() => expect(heading()).toBe('This job changed'));
    expect(document.body.textContent).toContain('under Scheduled jobs');
    expect(screen.queryByRole('button', { name: 'Read it again' })).toBeNull();
  });

  it('says a refused entry was not approved, with the server’s sentence', async () => {
    serve(
      [pending()],
      [
        viewState(400, 'refused', {
          message: 'That address is not one this deployment allows.',
        }),
      ],
    );
    render(Page);
    await loaded();
    await fireEvent.click(button('Approve all'));
    await waitFor(() => expect(heading()).toBe('Nothing was approved'));
    expect(document.body.textContent).toContain('That address is not one this deployment allows.');
    expect(button('Read it again')).toBeInTheDocument();
  });

  it('says a job decided elsewhere meanwhile changed nothing here', async () => {
    serve([pending()], [viewState(409, 'decided')]);
    render(Page);
    await loaded();
    await fireEvent.click(button('Approve all'));
    await waitFor(() => expect(heading()).toBe('Nothing left to approve'));
    expect(document.body.textContent).toContain('Nothing was changed here.');
  });
});

describe('every state has its own heading', () => {
  it.each([
    [200, 'decided', 'Nothing left to approve'],
    [404, 'dead', 'This link can’t be used'],
    [403, 'other_account', 'This link belongs to another account'],
  ])('%s %s', async (status, state, expected) => {
    serve([viewState(status, state)]);
    render(Page);
    await waitFor(() => expect(heading()).toBe(expected));
    expect(screen.queryByRole('button', { name: 'Approve all' })).toBeNull();
  });

  it('says the server could not be reached, and tries again', async () => {
    serve([pending()]);
    const fetchMock = globalThis.fetch as ReturnType<typeof vi.fn>;
    const real = fetchMock.getMockImplementation()!;
    fetchMock.mockImplementation(async (url: string, init: RequestInit = {}) => {
      if (url.startsWith(VIEW)) throw new TypeError('offline');
      return real(url, init);
    });
    render(Page);
    // The view never answered, so the page has only its own default name.
    await waitFor(() => expect(heading()).toBe('Couldn’t reach Istota'));
    fetchMock.mockImplementation(real);
    await fireEvent.click(button('Try again'));
    await loaded();
  });
});

describe('the link user’s language', () => {
  it('draws the page in the strings the answer carried and marks the document', async () => {
    serve([
      pending(JOB, {
        lang: 'pl',
        strings: {
          'page.job_approval.pending_heading': 'Zaplanowane zadanie prosi o dostęp do sieci',
          'page.job_approval.approve_all': 'Zatwierdź wszystko',
          'page.job_approval.access_open': 'Pełny dostęp',
          'page.job_approval.kind_host': 'Adres',
          'page.job_text.label_prompt': 'Polecenie',
          'page.job_text.publishes': 'Publikuje jako {name}.',
        },
      }),
    ]);
    const { container } = render(Page);
    await loaded();
    expect(heading()).toBe('Zaplanowane zadanie prosi o dostęp do sieci');
    expect(button('Zatwierdź wszystko')).toBeInTheDocument();
    expect(container.querySelector('.entries')?.textContent).toContain('Pełny dostęp');
    expect(container.querySelector('.entries')?.textContent).toContain('Adres');
    expect(screen.getByText('Polecenie')).toBeInTheDocument();
    expect(document.documentElement.lang).toBe('pl');
  });

  it('draws the job’s text in the strings too, with the value in place', async () => {
    serve([
      pending(
        { ...JOB, job: { ...TEXT, publish_shared_kv: 'news' } },
        { lang: 'pl', strings: { 'page.job_text.publishes': 'Publikuje jako {name}.' } },
      ),
    ]);
    const { container } = render(Page);
    await loaded();
    const line = [...container.querySelectorAll('p')].find((p) =>
      p.textContent?.includes('Publikuje'),
    );
    expect(line?.textContent?.replace(/\s+/g, ' ').trim()).toBe('Publikuje jako news.');
    expect(line?.querySelector('code')?.textContent).toBe('news');
  });

  it('stays English without strings', async () => {
    serve([pending()]);
    render(Page);
    await loaded();
    expect(heading()).toBe('A scheduled job asks for network access');
    expect(document.documentElement.lang).toBe('en');
  });
});
