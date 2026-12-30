import { describe, it, expect, afterEach, beforeEach, vi } from 'vitest';
import { render, cleanup, fireEvent, screen, waitFor } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';

const mocks = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => mocks);
await fillApiDouble(mocks);

const { getRoomGroup, putRoomGroup, putRoomRun } = mocks;

import RoomGroupLink from './RoomGroupLink.svelte';
import { gapReason } from './roomGroupGap';
import type { RoomAudienceGap } from '$lib/api';
import { selectName } from '$lib/test/select';

const LABEL = 'Group this room is linked to';

function link(over: Record<string, unknown> = {}) {
  return {
    group_id: null,
    group_name: null,
    can_set: true,
    refusal: null,
    choices: [
      { group_id: 'fam', display_name: 'Family' },
      { group_id: 'club', display_name: 'Club' },
    ],
    ...over,
  };
}

/** bits-ui commits an item on pointerup, so a plain click selects nothing. */
async function pick(optionLabel: string) {
  const trigger = screen.getByRole('button', { name: selectName(LABEL) });
  await fireEvent.pointerDown(trigger, { pointerType: 'mouse', button: 0 });
  await fireEvent.pointerUp(trigger, { pointerType: 'mouse', button: 0 });
  await fireEvent.click(trigger);
  const item = screen.getByText(optionLabel).closest('[data-select-item]');
  if (!item) throw new Error(`no option ${optionLabel}`);
  await fireEvent.pointerMove(item, { pointerType: 'mouse' });
  await fireEvent.pointerDown(item, { pointerType: 'mouse', button: 0 });
  await fireEvent.pointerUp(item, { pointerType: 'mouse', button: 0 });
}

beforeEach(() => {
  getRoomGroup.mockReset();
  putRoomGroup.mockReset();
  putRoomRun.mockReset();
});

afterEach(() => cleanup());

describe('RoomGroupLink', () => {
  it('links the room to the group the host picks', async () => {
    getRoomGroup.mockResolvedValue(link());
    putRoomGroup.mockResolvedValue(link({ group_id: 'fam', group_name: 'Family' }));
    render(RoomGroupLink, { roomId: 4 });
    await screen.findByText(/Link a group/);
    await pick('Family');
    expect(putRoomGroup).toHaveBeenCalledWith(4, 'fam');
    await screen.findByText(/carry this group's memory/);
  });

  it('unlinks with "No group"', async () => {
    getRoomGroup.mockResolvedValue(link({ group_id: 'fam', group_name: 'Family' }));
    putRoomGroup.mockResolvedValue(link());
    render(RoomGroupLink, { roomId: 4 });
    await screen.findByText(/carry this group's memory/);
    await pick('No group');
    expect(putRoomGroup).toHaveBeenCalledWith(4, null);
  });

  it('is read-only for a member who is not the host, and says why', async () => {
    getRoomGroup.mockResolvedValue(
      link({
        group_id: 'fam',
        group_name: 'Family',
        can_set: false,
        refusal: 'Only this room’s host (alice) can change its settings.',
        choices: [],
      }),
    );
    render(RoomGroupLink, { roomId: 4 });
    await screen.findByText(/host \(alice\)/);
    const trigger = screen.getByRole('button', { name: selectName(LABEL) });
    expect(trigger.hasAttribute('disabled') || trigger.getAttribute('data-disabled') !== null).toBe(
      true,
    );
    expect(trigger.textContent).toContain('Family');
  });

  it('shows the server’s refusal and keeps the old link', async () => {
    getRoomGroup.mockResolvedValue(link());
    putRoomGroup.mockRejectedValue(new Error("You are not a member of group 'club'."));
    render(RoomGroupLink, { roomId: 4 });
    await screen.findByText(/Link a group/);
    await pick('Club');
    await waitFor(() => expect(screen.getByText(/not a member of group 'club'/)).toBeTruthy());
    expect(screen.getByText(/Link a group/)).toBeTruthy();
  });
});

describe('RoomGroupLink in a group-owned room', () => {
  it('shows the group the room belongs to, fixed, with a link to Groups', async () => {
    getRoomGroup.mockResolvedValue(
      link({
        group_id: 'team',
        group_name: 'Team',
        can_set: false,
        refusal: 'This room’s membership follows group team.',
        choices: [],
        managed: true,
        manage_url: '/istota/groups/?group=team',
      }),
    );
    render(RoomGroupLink, { roomId: 4 });
    await screen.findByText(/Membership follows Team/);
    expect(screen.queryByRole('button', { name: selectName(LABEL) })).toBeNull();
    const to = screen.getByRole('link', { name: 'Open Team in Groups' });
    expect(to.getAttribute('href')).toBe('/istota/groups/?group=team');
  });
});

describe('RoomGroupLink: who runs the room', () => {
  const alice = { user_id: 'alice', display_name: 'Alice' };
  const website = (handover: Record<string, unknown>, over: Record<string, unknown> = {}) =>
    link({
      group_id: 'website',
      group_name: 'Website',
      handover: { state: 'linked', step: null, host: alice, ...handover },
      gap: null,
      ...over,
    });
  const show = (handover: Record<string, unknown>, userId = 'alice') => {
    getRoomGroup.mockResolvedValue(website(handover));
    const onChanged = vi.fn();
    render(RoomGroupLink, { roomId: 4, userId, onChanged });
    return onChanged;
  };
  const step = (name: string) => screen.findByRole('button', { name });

  it('is offered by the host, who can withdraw it', async () => {
    const onChanged = show({ step: 'offer' });
    putRoomRun.mockResolvedValueOnce(website({ state: 'offered', step: 'release' }));
    await fireEvent.click(await step('Let the group run this room'));
    expect(putRoomRun).toHaveBeenLastCalledWith(4, true);
    await screen.findByText('Waiting for an owner of Website to accept');
    expect(onChanged).toHaveBeenCalledOnce();
    putRoomRun.mockResolvedValueOnce(website({ step: 'offer' }));
    await fireEvent.click(await step('Withdraw'));
    expect(putRoomRun).toHaveBeenLastCalledWith(4, false);
    await step('Let the group run this room');
    expect(onChanged).toHaveBeenCalledTimes(2);
  });

  it('is accepted by an owner, who can give it back', async () => {
    show({ state: 'offered', step: 'accept' }, 'bob');
    putRoomRun.mockResolvedValueOnce(website({ state: 'run', step: 'release' }));
    await screen.findByText('Alice offered this room to Website');
    await fireEvent.click(await step('Accept'));
    expect(putRoomRun).toHaveBeenLastCalledWith(4, true);
    await screen.findByText('Run by the group Website');
    // Nothing is left to press after this, and the focus stays in the section.
    putRoomRun.mockResolvedValueOnce(website({ step: null }));
    const release = await step('Give it back to Alice');
    release.focus();
    await fireEvent.click(release);
    expect(putRoomRun).toHaveBeenLastCalledWith(4, false);
    await waitFor(() => expect(release).not.toBeInTheDocument());
    expect(document.activeElement).toBe(document.querySelector('.group-link'));
  });

  it.each([
    [{ state: 'offered' }, 'Waiting for an owner of Website to accept'],
    [
      { state: 'offered', owner_here: false },
      'Waiting for an owner of Website to join this room and accept',
    ],
    [{ state: 'run' }, 'Run by the group Website'],
  ])('tells a member and offers them no step', async (handover, line) => {
    show(handover, 'carol');
    await screen.findByText(line);
    expect(
      screen.getAllByRole('button').map((b) => b.getAttribute('aria-label') ?? b.textContent),
    ).toHaveLength(1);
  });

  it('says nothing about a room nobody is handing over', async () => {
    show({}, 'carol');
    await screen.findByText(/carry this group's memory/);
    expect(screen.queryByText(/Run by|Waiting for/)).toBeNull();
  });

  it.each([
    [alice, 'Take it back', false],
    [null, 'Give it back', true],
  ])('says who has the room afterwards', async (host, name, warned) => {
    show({ state: 'run', step: 'release', host });
    await step(name);
    expect(!!screen.queryByText(/no host until a member takes over/)).toBe(warned);
  });

  it('shows a refusal and what the room is now', async () => {
    const onChanged = show({ state: 'offered', step: 'accept' }, 'bob');
    await step('Accept');
    putRoomRun.mockRejectedValue(new Error('This room has no host.'));
    getRoomGroup.mockResolvedValue(website({}));
    await fireEvent.click(await step('Accept'));
    await screen.findByText('This room has no host.');
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Accept' })).toBeNull());
    expect(onChanged).not.toHaveBeenCalled();
  });
});

describe('gapReason', () => {
  const none = { names: [], count: 0 };
  const gap = (over: Partial<RoomAudienceGap>) =>
    gapReason({ users: none, guests: none, bots: 0, list_unknown: false, ...over }, 'Website');
  const LEAD = "Website's notes and files aren't used here.";

  it.each<[Partial<RoomAudienceGap>, string]>([
    [{ users: { names: ['Dana'], count: 1 } }, "Dana isn't in the group."],
    [
      { users: { names: ['Dana', 'Erin', 'Frank'], count: 5 } },
      "Dana, Erin, Frank and 2 others aren't in the group.",
    ],
    [{ users: { names: [], count: 2 } }, "Someone here isn't in the group."],
    [
      { guests: { names: ['Max Rossi'], count: 2 } },
      "Max Rossi and 1 other can't be matched to anyone in the group.",
    ],
    [{ guests: { names: [], count: 1 } }, "Someone here can't be identified."],
    [
      { users: { names: ['Dana'], count: 1 }, bots: 1, list_unknown: true },
      "Dana isn't in the group. Another bot reads this room.",
    ],
    [{ list_unknown: true }, "Who is in the room couldn't be checked."],
  ])('says who is in the way', (over, why) => {
    expect(gap(over)).toBe(`${LEAD} ${why}`);
  });

  it('takes the place of the caption, for every member', async () => {
    getRoomGroup.mockResolvedValue(
      link({
        group_id: 'website',
        group_name: 'Website',
        can_set: false,
        gap: { users: { names: ['Dana'], count: 1 }, guests: none, bots: 0, list_unknown: false },
      }),
    );
    render(RoomGroupLink, { roomId: 4 });
    await screen.findByText(new RegExp("Dana isn't in the group"));
    expect(screen.queryByText(/carry this group's memory/)).toBeNull();
  });
});
