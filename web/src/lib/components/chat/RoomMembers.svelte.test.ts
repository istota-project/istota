import { describe, it, expect, afterEach, beforeEach, vi } from 'vitest';
import { render, cleanup, fireEvent, screen, waitFor } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';

const mocks = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => mocks);
await fillApiDouble(mocks);
const invalidateNavUnreadCounts = vi.hoisted(() => vi.fn());
vi.mock('$lib/stores/navUnread', () => ({ invalidateNavUnreadCounts }));

const { getRoomMembers, getChatUsers, addRoomMember, removeRoomMember } = mocks;

import RoomMembers from './RoomMembers.svelte';
import { selectName } from '$lib/test/select';

const ALICE = { user_id: 'alice', display_name: 'Alice', is_owner: true };
const BOB = { user_id: 'bob', display_name: 'Bob', is_owner: false };

function listing(overrides: Record<string, unknown> = {}) {
  return { members: [ALICE], can_manage: true, message_count: 412, ...overrides };
}

/** bits-ui's select commits on pointerup, not on click. */
async function pick(ariaLabel: string, optionLabel: string) {
  const trigger = screen.getByRole('button', { name: selectName(ariaLabel) });
  await fireEvent.pointerDown(trigger, { pointerType: 'mouse', button: 0 });
  await fireEvent.pointerUp(trigger, { pointerType: 'mouse', button: 0 });
  await fireEvent.click(trigger);
  const item = screen.getByText(optionLabel).closest('[data-select-item]');
  if (!item) throw new Error(`no option ${optionLabel}`);
  await fireEvent.pointerMove(item, { pointerType: 'mouse' });
  await fireEvent.pointerDown(item, { pointerType: 'mouse', button: 0 });
  await fireEvent.pointerUp(item, { pointerType: 'mouse', button: 0 });
}

function button(label: string): HTMLButtonElement {
  const found = [...document.querySelectorAll('button')].find(
    (b) => b.textContent?.trim() === label,
  );
  if (!found) throw new Error(`no button ${label}`);
  return found as HTMLButtonElement;
}

beforeEach(() => {
  invalidateNavUnreadCounts.mockClear();
  getRoomMembers.mockReset();
  getChatUsers.mockReset();
  addRoomMember.mockReset();
  removeRoomMember.mockReset();
  getChatUsers.mockResolvedValue({
    users: [
      { user_id: 'alice', display_name: 'Alice' },
      { user_id: 'bob', display_name: 'Bob' },
    ],
  });
});

afterEach(() => cleanup());

describe('RoomMembers', () => {
  it('offers no add on an email thread room and says why', async () => {
    getRoomMembers.mockResolvedValue(listing({ email_thread: true }));
    render(RoomMembers, { roomId: 1, userId: 'alice' });
    await screen.findByText(/belongs to its host/);
    expect(screen.queryByRole('button', { name: /^Member to add(?: |$)/ })).toBeNull();
    expect(getChatUsers).not.toHaveBeenCalled();
  });

  it('lists the members and offers only people not already in the room', async () => {
    getRoomMembers.mockResolvedValue(listing());
    render(RoomMembers, { roomId: 1, userId: 'alice' });
    await screen.findByText('Alice');
    expect(screen.getByText('created the room')).toBeTruthy();
    await pick('Member to add', 'Bob');
    expect(screen.queryAllByText('Alice')).toHaveLength(1);
  });

  it('hands a picked add to its owner to confirm, with the room’s message count', async () => {
    getRoomMembers.mockResolvedValue(listing());
    const onRequestAdd = vi.fn();
    render(RoomMembers, { roomId: 1, userId: 'alice', onRequestAdd });
    await screen.findByText('Alice');
    await pick('Member to add', 'Bob');
    await fireEvent.click(button('Add'));
    // The confirmation is the owner's, so nothing is sent from here.
    expect(onRequestAdd).toHaveBeenCalledWith({
      userId: 'bob',
      displayName: 'Bob',
      messageCount: 412,
    });
    expect(addRoomMember).not.toHaveBeenCalled();
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('shows the owner’s add failure beside the list', async () => {
    getRoomMembers.mockResolvedValue(listing());
    render(RoomMembers, { roomId: 1, userId: 'alice', addError: 'room is full' });
    expect(await screen.findByText('room is full')).toBeTruthy();
  });

  it('lets the creator remove a member', async () => {
    getRoomMembers.mockResolvedValue(listing({ members: [ALICE, BOB] }));
    removeRoomMember.mockResolvedValue(undefined);
    render(RoomMembers, { roomId: 1, userId: 'alice' });
    await screen.findByText('Bob');
    await fireEvent.click(button('Remove'));
    await waitFor(() => expect(removeRoomMember).toHaveBeenCalledWith(1, 'bob'));
  });

  it('offers a member only their own Leave, and no add', async () => {
    getRoomMembers.mockResolvedValue(listing({ members: [ALICE, BOB], can_manage: false }));
    render(RoomMembers, { roomId: 1, userId: 'bob' });
    await screen.findByText('Bob');
    expect(button('Leave')).toBeTruthy();
    expect(screen.queryByText('Remove')).toBeNull();
    expect(screen.queryByRole('button', { name: /^Member to add(?: |$)/ })).toBeNull();
    expect(getChatUsers).not.toHaveBeenCalled();
  });

  it('hands a leave to the page rather than reloading a room no longer theirs', async () => {
    getRoomMembers.mockResolvedValue(listing({ members: [ALICE, BOB], can_manage: false }));
    removeRoomMember.mockResolvedValue(undefined);
    const onLeft = vi.fn();
    render(RoomMembers, { roomId: 1, userId: 'bob', onLeft });
    await screen.findByText('Bob');
    getRoomMembers.mockClear();
    await fireEvent.click(button('Leave'));
    await waitFor(() => expect(onLeft).toHaveBeenCalled());
    expect(removeRoomMember).toHaveBeenCalledWith(1, 'bob');
    expect(getRoomMembers).not.toHaveBeenCalled();
    expect(invalidateNavUnreadCounts).toHaveBeenCalledOnce();
  });

  it('says a WhatsApp group is managed in WhatsApp, and offers no change', async () => {
    getRoomMembers.mockResolvedValue(
      listing({
        whatsapp_group: true,
        members: [ALICE, { ...BOB, removable: false }],
        can_manage: false,
      }),
    );
    render(RoomMembers, { roomId: 1, userId: 'bob' });
    expect(await screen.findByText(/changed in WhatsApp/)).toBeTruthy();
    expect(screen.queryByText('Leave')).toBeNull();
    expect(screen.queryByRole('button', { name: /^Member to add(?: |$)/ })).toBeNull();
    expect(getChatUsers).not.toHaveBeenCalled();
  });

  it('lets the creator remove someone the WhatsApp group does not list', async () => {
    getRoomMembers.mockResolvedValue(
      listing({
        whatsapp_group: true,
        members: [ALICE, { ...BOB, removable: true }],
        can_manage: false,
      }),
    );
    removeRoomMember.mockResolvedValue(undefined);
    render(RoomMembers, { roomId: 1, userId: 'alice' });
    await screen.findByText('Bob');
    await fireEvent.click(button('Remove'));
    await waitFor(() => expect(removeRoomMember).toHaveBeenCalledWith(1, 'bob'));
  });

  it('says a Talk room is managed in Talk, and offers no change', async () => {
    getRoomMembers.mockResolvedValue(listing({ members: [ALICE, BOB], can_manage: false }));
    render(RoomMembers, { roomId: 1, userId: 'bob', talkBound: true });
    expect(await screen.findByText(/changed in Talk/)).toBeTruthy();
    expect(screen.queryByText('Leave')).toBeNull();
  });

  it('reports a refused change beside the list', async () => {
    getRoomMembers.mockResolvedValue(listing({ members: [ALICE, BOB] }));
    removeRoomMember.mockRejectedValue(new Error('member has a task in progress'));
    render(RoomMembers, { roomId: 1, userId: 'alice' });
    await screen.findByText('Bob');
    await fireEvent.click(button('Remove'));
    expect(await screen.findByText('member has a task in progress')).toBeTruthy();
    expect(invalidateNavUnreadCounts).not.toHaveBeenCalled();
  });

  it('offers no add control in a private phone room', async () => {
    getRoomMembers.mockResolvedValue(listing());
    render(RoomMembers, { roomId: 1, userId: 'alice', phoneLabel: 'SMS' });
    await screen.findByText('Alice');
    expect(screen.getByText(/SMS transcript has one reader/)).toBeTruthy();
    expect(screen.queryByRole('button', { name: /^Member to add(?: |$)/ })).toBeNull();
    expect(getChatUsers).not.toHaveBeenCalled();
  });
});

describe('RoomMembers in a group-owned room', () => {
  it('says membership follows the group and links to it, with no per-room changes', async () => {
    getRoomMembers.mockResolvedValue(
      listing({
        members: [ALICE, BOB],
        can_manage: false,
        managed_by: {
          group_id: 'team',
          display_name: 'Team',
          manage_url: '/istota/groups/?group=team',
          is_owner: false,
        },
      }),
    );
    render(RoomMembers, { roomId: 1, userId: 'bob' });
    await screen.findByText(/Membership follows Team/);
    const link = screen.getByRole('link', { name: 'Manage membership in Groups' });
    expect(link.getAttribute('href')).toBe('/istota/groups/?group=team');
    expect(screen.queryByText('Leave')).toBeNull();
    expect(screen.queryByText('Remove')).toBeNull();
    expect(screen.queryByText('created the room')).toBeNull();
    expect(screen.queryByRole('button', { name: /^Member to add(?: |$)/ })).toBeNull();
    expect(getChatUsers).not.toHaveBeenCalled();
  });
});

describe('RoomMembers in a room its group runs', () => {
  it('leaves membership to the app the room is on', async () => {
    getRoomMembers.mockResolvedValue(
      listing({
        members: [ALICE, BOB],
        can_manage: false,
        whatsapp_group: true,
        managed_by: null,
        run_by: {
          group_id: 'team',
          display_name: 'Team',
          manage_url: '/istota/groups/?group=team',
          is_owner: true,
        },
      }),
    );
    render(RoomMembers, { roomId: 1, userId: 'bob' });
    await screen.findByText(/changed in WhatsApp/);
    expect(screen.queryByText(/Membership follows/)).toBeNull();
  });
});
