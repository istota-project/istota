import { afterEach, expect, it } from 'vitest';
import { cleanup, render, screen } from '@testing-library/svelte';
import JobText from './JobText.svelte';

const job = {
  run_state: 'running',
  digest: 'a'.repeat(64),
  once: false,
  waiting: false,
  reach: 'private',
  settable: true,
  needs_approval: { public: true, open: true },
  prompt: 'Read the news and summarise it.',
  command: '',
  skill: '',
  skill_args: '',
  publish_shared_kv: '',
  publish_shared_kv_trusted: false,
  hidden_characters: false,
};

afterEach(cleanup);

// No user context is set here: a signed-out page renders this too.
it('renders the job text with no signed-in user', () => {
  render(JobText, {
    props: { job: { ...job, precheck: 'email watch', publish_shared_kv: 'news' } as never },
  });
  expect(screen.getByText('Read the news and summarise it.')).toBeInTheDocument();
  expect(screen.getByText('email watch')).toBeInTheDocument();
  expect(screen.getByText(/Publishes its answer/)).toBeInTheDocument();
  expect(screen.queryByText(/characters a browser does not draw/)).toBeNull();
});

it('says when the text holds characters a browser does not draw', () => {
  render(JobText, { props: { job: { ...job, hidden_characters: true } as never } });
  expect(screen.getByText(/characters a browser does not draw/)).toBeInTheDocument();
  expect(screen.queryByText(/The changes above may not include them/)).toBeNull();
});
