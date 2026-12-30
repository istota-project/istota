/**
 * The detail modal, and the rendering rule the whole feature rests on.
 *
 * A gated email's sender and subject are **attacker-supplied**, and they reach
 * this component through `title` and `body`. The server flattens the markup
 * characters that would turn a subject into a live link in a Talk room, but the
 * browser is the surface that would execute one — so the rule here is separate:
 * every field is a text node but the body, which is markdown drawn by
 * `renderNotice`, the one `{@html}` in this feature.
 */
import { describe, it, expect, afterEach } from 'vitest';
import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { render, cleanup, screen, fireEvent } from '@testing-library/svelte';
import type { NotificationAction, ResolvedNotification } from '$lib/api';
import ConfirmationCard from '$lib/components/chat/ConfirmationCard.svelte';
import NotificationDetail from './NotificationDetail.svelte';

afterEach(cleanup);

const here = dirname(fileURLToPath(import.meta.url));

const action = (over: Partial<NotificationAction> = {}): NotificationAction => ({
  id: 'confirm',
  label: 'Confirm',
  kind: 'primary',
  method: 'POST',
  endpoint: '/chat/tasks/1/confirm',
  href: null,
  ...over,
});

function item(over: Partial<ResolvedNotification> = {}): ResolvedNotification {
  return {
    id: 1,
    source: 'confirmation',
    severity: 'warning',
    actionable: true,
    title: 'Email from a stranger is waiting for your approval',
    body: 'Nothing has been run, and the message body is not shown.',
    link: null,
    occurrences: 1,
    created_at: '2026-08-01T00:00:00.000Z',
    updated_at: '2026-08-01T00:00:00.000Z',
    seen_at: null,
    object_type: 'task',
    object_id: '1',
    actions: [action(), action({ id: 'discard', label: 'Discard', kind: 'danger' })],
    status_note: null,
    ...over,
  };
}

const noop = () => {};

function open(over: Partial<ResolvedNotification> = {}) {
  return render(NotificationDetail, {
    item: item(over),
    open: true,
    onOpenChange: noop,
    onAction: noop,
    onDismiss: noop,
  });
}

describe('untrusted content', () => {
  const HOSTILE = '<img src=x onerror="alert(1)"> [click me](http://evil.example) *bold*';

  it('renders a title containing markup characters as a text node', () => {
    open({ title: HOSTILE });
    // `getByText` matches the text content, so this passing at all means the
    // characters survived as text. The assertions below are what make it
    // falsifiable: with `{@html}` the <img> would be an element and the
    // remaining text would no longer read as one string.
    expect(screen.getByText(HOSTILE)).toBeInTheDocument();
  });

  it('injects no element from a hostile title', () => {
    const { container } = open({ title: HOSTILE });
    expect(container.querySelector('img')).toBeNull();
    expect(container.ownerDocument.querySelector('img')).toBeNull();
  });

  it('draws no element of a hostile body, and says where its link goes', () => {
    open({ body: HOSTILE, title: 'Held mail' });
    const body = document.querySelector('.detail-body')!;
    expect(body.querySelector('img')).toBeNull();
    expect(body.textContent).toContain('<img src=x onerror="alert(1)">');
    expect(body.textContent).toContain('click me (evil.example)');
  });

  it('uses {@html} for the body alone, through renderNotice', () => {
    // The rule is per-file rather than per-render, because the hazard is a
    // future edit rather than today's markup: one such tag added anywhere in
    // this feature makes a stranger's subject line executable, and no rendering
    // test written against today's fields would catch it.
    //
    // Comments are stripped first. Each of these files *documents* the rule in
    // its own header, so a raw-file match reports the prose that states the
    // invariant as a breach of it — DraftCard's own source assertion carries a
    // note about the same trap, having solved it by policing its wording
    // instead. A real tag is in markup, not in a comment, so stripping cannot
    // hide one.
    const strip = (src: string) =>
      src
        .replace(/<!--[\s\S]*?-->/g, '')
        .replace(/\/\*[\s\S]*?\*\//g, '')
        .replace(/^\s*\/\/.*$/gm, '');
    for (const file of [
      'NotificationDetail.svelte',
      'NotificationItem.svelte',
      'NotificationPanel.svelte',
      'NotificationBell.svelte',
    ]) {
      const tags = strip(readFileSync(resolve(here, file), 'utf8')).match(/\{@html[^}]*\}/g) ?? [];
      expect(tags).toEqual(
        file === 'NotificationDetail.svelte'
          ? ['{@html renderNotice(item.body)}', '{@html renderNotice(item.status_note)}']
          : [],
      );
    }
  });
});

describe('actions', () => {
  it('renders every action, not just the two the row shows', () => {
    open({
      actions: [
        action(),
        action({ id: 'discard', label: 'Discard', kind: 'danger' }),
        action({ id: 'third', label: 'Third', kind: 'default' }),
      ],
    });
    expect(screen.getByText('Confirm')).toBeInTheDocument();
    expect(screen.getByText('Discard')).toBeInTheDocument();
    expect(screen.getByText('Third')).toBeInTheDocument();
  });

  it('offers a Close that leaves the notification alone', async () => {
    // The complaint this came from: Dismiss sat alone in the slot a Cancel
    // occupies everywhere else in the app, so the obvious way to get rid of the
    // popup silently closed the notification -- and nothing in this feature
    // lists closed rows, so the item was simply gone.
    const seen: string[] = [];
    render(NotificationDetail, {
      item: item(),
      open: true,
      onOpenChange: (next: boolean) => seen.push(`open:${next}`),
      onAction: noop,
      onDismiss: () => seen.push('dismiss'),
    });
    await fireEvent.click(screen.getByText('Close'));
    // Closed, and *not* dismissed. Asserting both is the point: a Close wired
    // to onDismiss would pass a test that only checked the modal shut.
    expect(seen).toEqual(['open:false']);
  });

  it('still dismisses from Dismiss, on a row that has one', async () => {
    const seen: string[] = [];
    render(NotificationDetail, {
      item: item({ actions: [] }),
      open: true,
      onOpenChange: noop,
      onAction: noop,
      onDismiss: () => seen.push('dismiss'),
    });
    await fireEvent.click(screen.getByText('Dismiss'));
    expect(seen).toEqual(['dismiss']);
  });

  it('offers Dismiss on a row nobody can explain', () => {
    // The case it exists for: a row whose source is gone has no actions at all,
    // so without Dismiss there would be nothing on the modal that clears it.
    open({ actions: [], status_note: "This notification's source is no longer available." });
    expect(screen.getByText('Dismiss')).toBeInTheDocument();
  });

  it('does not offer Dismiss beside real actions', () => {
    // Close / Dismiss / Confirm / Discard is two pairs the reader cannot tell
    // apart. Answering the question is what closes a held email; Close closes
    // the window. So Dismiss is not offered when the row has actions of its own.
    open({ actions: [action(), action({ id: 'discard', label: 'Discard', kind: 'danger' })] });
    expect(screen.getByText('Confirm')).toBeInTheDocument();
    expect(screen.getByText('Close')).toBeInTheDocument();
    expect(screen.queryByText('Dismiss')).not.toBeInTheDocument();
  });

  it('offers Dismiss beside link actions on a row marked dismissible', async () => {
    // ISSUE-1297: an assignment notice's actions only open pages, so none of them
    // answers it, and without Dismiss nothing on the modal would clear it.
    const seen: string[] = [];
    render(NotificationDetail, {
      item: item({
        dismissible: true,
        actions: [
          action({
            id: 'open-assignment',
            label: 'Open assignment',
            method: 'LINK',
            endpoint: null,
            href: '/settings/assignments/open/41',
          }),
        ],
      }),
      open: true,
      onOpenChange: noop,
      onAction: noop,
      onDismiss: () => seen.push('dismiss'),
    });
    expect(screen.getByText('Open assignment')).toBeInTheDocument();
    await fireEvent.click(screen.getByText('Dismiss'));
    expect(seen).toEqual(['dismiss']);
  });

  it('offers no Dismiss where the server withholds it from a row with no actions', () => {
    // #1379: a held mail that is being sent. Cleared now, the question would be
    // lost if the send fails.
    open({ actions: [], dismissible: false, status_note: 'This message is being sent.' });
    expect(screen.getByText('Close')).toBeInTheDocument();
    expect(screen.queryByText('Dismiss')).not.toBeInTheDocument();
  });

  it('offers Dismiss on a row with no actions when the server says nothing', () => {
    open({ actions: [], dismissible: null });
    expect(screen.getByText('Dismiss')).toBeInTheDocument();
  });

  it('does not offer an action whose path fails the allowlist', () => {
    // The modal renders every action, so nothing is being truncated here — an
    // action that cannot be issued is simply not offered, rather than rendered
    // as a button that refuses when pressed.
    const { container } = open({
      actions: [
        action({
          id: 'bad',
          label: 'Bad link',
          method: 'LINK',
          endpoint: null,
          href: 'https://evil.example',
        }),
        action({ id: 'trav', label: 'Traversal', endpoint: '/chat/tasks/1/../../admin' }),
        action(),
      ],
    });
    expect(screen.getByText('Confirm')).toBeInTheDocument();
    expect(screen.queryByText('Bad link')).toBeNull();
    expect(screen.queryByText('Traversal')).toBeNull();
    expect(container.ownerDocument.querySelector('a[href*="evil.example"]')).toBeNull();
  });

  it('does not render a link the allowlist refuses', () => {
    const { container } = open({ link: 'javascript:alert(1)' });
    expect(container.ownerDocument.querySelector('.detail-link')).toBeNull();
  });

  it('renders a link the allowlist accepts', () => {
    const { container } = open({ link: '/health/labs' });
    expect(container.ownerDocument.querySelector('a[href$="/health/labs"]')).not.toBeNull();
  });

  it('renders a LINK action as a real anchor', () => {
    const { container } = open({
      actions: [
        action({ id: 'open', label: 'Open', method: 'LINK', endpoint: null, href: '/health' }),
      ],
    });
    const anchor = container.ownerDocument.querySelector('a[href$="/health"]');
    expect(anchor).not.toBeNull();
    // A page the client routes itself: no full navigation.
    expect(anchor!.hasAttribute('data-sveltekit-reload')).toBe(false);
  });

  it('makes a deep link the server answers do a full navigation (#624)', () => {
    // The frontend is prerendered with no route at `/chat/r/…`, so the client
    // must hand the link to the server's redirect instead of routing it.
    const { container } = open({
      actions: [
        action({
          id: 'open',
          label: 'Open',
          method: 'LINK',
          endpoint: null,
          href: '/chat/r/rm_abc/t/31',
        }),
      ],
    });
    const anchor = container.ownerDocument.querySelector('a[href$="/chat/r/rm_abc/t/31"]');
    expect(anchor?.hasAttribute('data-sveltekit-reload')).toBe(true);
  });

  it("makes an assignment's folder link do a full navigation (#848)", () => {
    const { container } = open({
      actions: [
        action({
          id: 'open-folder',
          label: 'Open folder',
          method: 'LINK',
          endpoint: null,
          href: '/files/assignments/7',
        }),
      ],
    });
    const anchor = container.ownerDocument.querySelector('a[href$="/files/assignments/7"]');
    expect(anchor?.hasAttribute('data-sveltekit-reload')).toBe(true);
  });
});

describe('a question of the bot', () => {
  const approval = {
    question: 'It is **worth** fixing.\n\nShould I file an issue in `tracker`?',
    action: 'File an issue in <b>tracker</b>',
  };
  const contents = () =>
    [...document.querySelectorAll('.body.markdown, .confirm-label')].map((el) => el.outerHTML);

  it('is exactly what the approval card in the chat holds', () => {
    render(ConfirmationCard, { text: approval.question, approvalAction: approval.action });
    const card = contents();
    cleanup();
    open({ approval, body: 'The plain body.' });
    expect(contents()).toEqual(card);
    expect(card).toHaveLength(2);
    expect(screen.queryByText('The plain body.')).toBeNull();
    expect(document.querySelectorAll('.body.markdown p')).toHaveLength(2);
    expect(document.querySelector('.confirm-action')?.textContent).toBe(approval.action);
  });

  it('draws no raw markup out of the text', () => {
    open({ approval: { question: '<img src=x onerror="alert(1)">', action: null } });
    expect(document.querySelector('.detail-approval img')).toBeNull();
  });
});

describe('status note', () => {
  it('is shown when there are no actions', () => {
    // "No actions because this draft is mid-send" and "no actions because
    // nobody registered this source" are different things to tell someone; an
    // empty action list alone conflates them.
    open({ actions: [], status_note: 'This message is being sent.' });
    expect(screen.getByText('This message is being sent.')).toBeInTheDocument();
  });

  it('is absent when the source had nothing to say', () => {
    const { container } = open({ status_note: null });
    expect(container.ownerDocument.querySelector('.detail-note')).toBeNull();
  });
});

describe('mounting', () => {
  it('renders nothing without an item', () => {
    const { container } = render(NotificationDetail, {
      item: null,
      open: true,
      onOpenChange: noop,
      onAction: noop,
      onDismiss: noop,
    });
    expect(container.ownerDocument.querySelector('.ui-modal-content')).toBeNull();
  });
});

describe('the text of a notification', () => {
  const body = () => document.querySelector('.detail-body.markdown')!;

  it('is drawn as markdown, whatever its source', () => {
    open({
      source: 'task_alert',
      body: 'First **bold**.\nSame paragraph.\n\nSecond:\n\n- one\n- two\n\n> quoted\n>\n> more',
    });
    expect(body().querySelectorAll(':scope > p')).toHaveLength(2);
    expect(body().querySelector('strong')?.textContent).toBe('bold');
    expect(body().querySelector('p br')).not.toBeNull();
    expect(body().querySelectorAll('li')).toHaveLength(2);
    expect(body().querySelectorAll('blockquote p')).toHaveLength(2);
  });

  it('leaves nothing out', () => {
    open({
      body: 'From: Alice <alice@example.com>\n\n[x]: https://example.com "a hidden line"',
    });
    expect(body().textContent).toContain('a hidden line');
    expect(body().textContent).toContain('From: Alice <alice@example.com>');
    expect(body().querySelector('a[href^="mailto:"]')).toBeNull();
  });

  it('draws the commands a status note names', () => {
    open({ actions: [], status_note: 'Re-enable it with `!cron enable digest`.' });
    expect(document.querySelector('.detail-note code')?.textContent).toBe('!cron enable digest');
  });
});
