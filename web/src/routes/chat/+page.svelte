<script lang="ts">
  import { onMount, onDestroy, tick } from 'svelte';
  import { get } from 'svelte/store';
  import { createUrlSelection, type Params } from '$lib/navigation/urlSelection.svelte';
  import { codeSpans, describeRoomOff } from '$lib/roomOff';
  import { latest } from '@minot/ui/ui/latest';
  import { createDrawerClose } from '@minot/ui/ui/drawerClose';
  import { loadSetting } from '@minot/ui/ui/persisted';
  import {
    Plus,
    MessageSquare,
    ChevronDown,
    Star,
    CheckCheck,
    Users,
    PowerOff,
    EyeOff,
    TriangleAlert,
  } from '@lucide/svelte';
  import PhoneSurfaceIcon from '$lib/components/chat/PhoneSurfaceIcon.svelte';
  import RoomGlyph from '$lib/components/chat/RoomGlyph.svelte';
  import ArchivedRooms from '$lib/components/chat/ArchivedRooms.svelte';
  import {
    INCOGNITO_ROOM_TITLE,
    isWhatsAppGroup,
    phoneRoomTitle,
    sharedRoomTitle,
  } from '$lib/components/chat/roomGlyph';
  import ViewFilters from '$lib/components/ViewFilters.svelte';
  import { base } from '$app/paths';
  import {
    Icon,
    AppShell,
    ShellHeader,
    Sidebar,
    SidebarToggle,
    KebabMenu,
    Badge,
    Chip,
    ConfirmDialog,
    CountPill,
    EmptyState,
    ListRow,
    Alert,
    Button,
    CategoryGroup,
    IconButton,
    Input,
  } from '@minot/ui';
  import LoadingOctopus from '$lib/components/chat/LoadingOctopus.svelte';
  import { archivedRooms, isHiddenRoom, isListedRoom } from '$lib/stores/roomOrder';
  import { viewer } from '$lib/fileViewer/store.svelte';
  import { roomColorVar } from '$lib/roomColors';
  import Message from '$lib/components/chat/Message.svelte';
  import Composer from '$lib/components/chat/Composer.svelte';
  import RoomSettings from '$lib/components/chat/RoomSettings.svelte';
  import NewIncognitoRoomDialog from '$lib/components/chat/NewIncognitoRoomDialog.svelte';
  import { modelRefusalOf, type ModelRefusal } from '$lib/components/chat/modelPicker';
  import RoomMemory from '$lib/components/chat/RoomMemory.svelte';
  import { roomMenuItems } from '$lib/components/chat/roomMenu';
  import {
    isTap,
    nextActivation,
    UNCHANGED,
    type Activation,
    type PointerSample,
  } from '$lib/components/chat/tapActivation';
  import { startsNewDay } from '$lib/components/chat/dayDivider';
  import { getChatSession } from '$lib/stores/chat';
  import type { RoomPatch } from '$lib/api';
  import {
    REPLY_EXCERPT_CHARS,
    isClientOnly,
    placeSteerNotes,
    type MessageReply,
  } from '$lib/stores/segments';
  import {
    notifyError,
    notifySuccess,
    notifyWarning,
    dismissNotice,
  } from '@minot/ui/stores/notices';
  import { online, settledOnline } from '$lib/stores/connectivity';
  import { dropDraft } from '$lib/stores/drafts';
  import { dropQueue, MAX_QUEUED_PER_ROOM } from '$lib/stores/sendQueue';
  import { isImeComposing } from '$lib/platform/input';
  import type {
    ChatAttachment,
    ChatPane,
    ChatRoom,
    MailDiscuss,
    RoomMember,
    RoomOffView,
  } from '$lib/api';
  import { loadRoomMembers, dropRoomMembers } from '$lib/roomMembers';
  import { getCurrentUser } from '$lib/userContext';
  import {
    getSelectableBrains,
    type MentionCandidate,
  } from '$lib/components/chat/autocomplete/providers';

  const session = getChatSession();
  const {
    rooms,
    activeRoomId,
    messages,
    status,
    loaded,
    loadRefused,
    hasMore,
    loadingOlder,
    offlineTranscript,
    queuedCounts,
    view,
    scrollTarget,
    sendSettled,
    sendReturned,
    outboundDrafts,
    networkRequests,
    settledNetworkRequests,
    externalTurnDisplay,
    readOnView,
  } = session;

  type ChatSelection =
    | { kind: 'room'; room: string; task?: number; msg?: number; ts?: string }
    | { kind: 'view'; view: ChatPane }
    | { kind: 'empty' };
  let selectionReady = $state(false);
  // While the URL is read for `init`, which has the list to check a room against.
  let trustUrlRoom = false;

  async function applyChatSelection(selection: ChatSelection): Promise<void> {
    if (selection.kind === 'empty') return;
    if (selection.kind === 'view') await session.selectView(selection.view);
    else if (selection.task !== undefined) await session.jumpToTask(selection.room, selection.task);
    else if (selection.msg !== undefined) {
      if (selection.ts)
        await session.jumpToMsgId(selection.room, selection.msg, {
          ts: selection.ts,
          id: selection.msg,
        });
      else await session.jumpToMsgId(selection.room, selection.msg);
    } else await session.selectRoomByToken(selection.room);
  }

  const VIEW_LABELS: Record<ChatPane, string> = {
    all: 'All messages',
    unread: 'Unread',
    starred: 'Starred',
    archived: 'Archived',
  };

  const chatSel = createUrlSelection<ChatSelection>({
    key: 'chat',
    params: ['room', 'view', 'task', 'msg', 'ts'],
    compareKeys: ['room', 'view'],
    encode(selection) {
      if (selection.kind === 'empty') return {};
      if (selection.kind === 'view') return { view: selection.view };
      const params: Params = { room: selection.room };
      if (selection.task !== undefined) params.task = String(selection.task);
      else if (selection.msg !== undefined) {
        params.msg = String(selection.msg);
        if (selection.ts) params.ts = selection.ts;
      }
      return params;
    },
    decode(params) {
      if (params.room) {
        if (!trustUrlRoom && !get(rooms).some((room) => room.token === params.room)) return null;
        const selection: ChatSelection = { kind: 'room', room: params.room };
        const task = Number(params.task);
        const msg = Number(params.msg);
        if (Number.isSafeInteger(task) && task > 0) selection.task = task;
        else if (Number.isSafeInteger(msg) && msg > 0) {
          selection.msg = msg;
          if (params.ts) selection.ts = params.ts;
        }
        return selection;
      }
      if (params.view && Object.hasOwn(VIEW_LABELS, params.view)) {
        return { kind: 'view', view: params.view as ChatPane };
      }
      return null;
    },
    read() {
      // Initialization must apply the deep link before a seed can replace it.
      if (!selectionReady) return null;
      if ($view !== 'room') return { kind: 'view', view: $view };
      const room = $rooms.find((room) => room.id === $activeRoomId);
      return room ? { kind: 'room', room: room.token } : { kind: 'empty' };
    },
    apply: applyChatSelection,
  });
  chatSel.start();

  // Cross-room views: the transcript pane renders either the active room
  // ('room'), a read-only aggregate stream (all/unread/starred), or the
  // archived rooms.
  const inViewMode = $derived($view !== 'room');
  // An email thread the user has not listed goes in the collapsed "Email
  // threads" group rather than the main list, and an archived room in neither.
  // Both lists keep the store's activity order. The listing still carries
  // every room, since a deep link, the note's `re:` chip and the room stream
  // open a room by finding it there.
  const mainRooms = $derived($rooms.filter(isListedRoom));
  const hiddenRooms = $derived($rooms.filter(isHiddenRoom));
  const archived = $derived(archivedRooms($rooms));
  // Opened by the user, or by a hidden room *becoming* the one on screen.
  // Keyed on a boolean, not on `hiddenRooms`: that is a new array on every
  // room update, and the effect would reopen a group the user closed. A
  // derived boolean notifies only when it flips. Only the user's own toggle
  // is saved.
  const THREADS_KEY = 'chat:section:email-threads';
  let threadsOpen = $state(loadSetting<unknown>(THREADS_KEY, false) === true);
  const activeIsHidden = $derived(hiddenRooms.some((r) => r.id === $activeRoomId));
  $effect(() => {
    if (activeIsHidden) threadsOpen = true;
  });

  // Client-side total for the sidebar Unread badge (sum of per-room counts;
  // the active room is already held at 0 by the store). A hidden thread is
  // left out: the note in the private room is what tells the user about it.
  const unreadTotal = $derived(mainRooms.reduce((n, r) => n + (r.unread_count ?? 0), 0));
  const starredTotal = $derived(mainRooms.reduce((n, r) => n + (r.starred_count ?? 0), 0));

  // Where each held draft's card goes. A draft belongs to the turn that
  // composed it, so it renders under that turn when the turn is on screen —
  // that is where the drafted text and "this task also created a calendar
  // event" are legible together.
  //
  // Everything else — a task with no room at all (a cron job mailing an
  // external address), a turn paged out of view, a turn whose task row
  // retention has deleted — is in the notification bell. There used to be a
  // fallback strip above the transcript, and the invariant it carried still
  // holds: no draft can be hidden by not finding a home here. The inbox is
  // where it goes instead, which is also reachable from every other route.
  const draftsByTask = $derived.by(() => {
    const byTask = new Map<number, typeof $outboundDrafts>();
    if (inViewMode) return byTask; // aggregate panes are read-only surfaces
    for (const draft of $outboundDrafts) {
      if (draft.task_id == null) continue;
      const list = byTask.get(draft.task_id);
      if (list) list.push(draft);
      else byTask.set(draft.task_id, [draft]);
    }
    return byTask;
  });
  // The **assistant** row alone. A turn has a user row and an assistant row
  // sharing one task id, so keying on the id without the role renders every
  // card twice — and the card belongs under the answer, not under the question
  // that started the task.
  //
  // None in an email thread room: the thread is a view of the mail, so a held
  // mail shows its card and a link to the private chat, where it is acted on.
  // There, the draft goes under the email note: a system row about the thread
  // that carries the thread turn's task id.
  function draftsForRow(message: {
    role: string;
    taskId?: number | null;
    aboutRoom?: { token: string | null } | null;
  }) {
    if (readOnlyThread) return [];
    if (message.taskId == null) return [];
    const note = message.role === 'system' && !!message.aboutRoom?.token;
    if (message.role !== 'assistant' && !note) return [];
    return draftsByTask.get(message.taskId) ?? [];
  }
  // A job's declared network requests go under the reply of the task that wrote
  // the job, by the drafts' gates: the assistant row, not in an aggregate pane,
  // not in a read-only thread. The server already chose the task and its room.
  const networkRequestsByTask = $derived.by(() => {
    const byTask = new Map<number, typeof $networkRequests>();
    if (inViewMode) return byTask;
    for (const request of $networkRequests) {
      const list = byTask.get(request.task_id);
      if (list) list.push(request);
      else byTask.set(request.task_id, [request]);
    }
    return byTask;
  });
  function networkRequestsForRow(message: { role: string; taskId?: number | null }) {
    if (readOnlyThread || message.role !== 'assistant' || message.taskId == null) return [];
    return networkRequestsByTask.get(message.taskId) ?? [];
  }
  // A job decided from its card here, once the card has left the set.
  function settledNetworkRequestsForRow(message: { role: string; taskId?: number | null }) {
    if (inViewMode || readOnlyThread || message.role !== 'assistant' || message.taskId == null)
      return [];
    const live = new Set((networkRequestsByTask.get(message.taskId) ?? []).map((r) => r.subject));
    return $settledNetworkRequests.filter(
      (item) => item.task_id === message.taskId && !live.has(item.subject),
    );
  }

  const draftActions = {
    approve: (id: number) => session.answerDraft(id, 'approve'),
    discard: (id: number) => session.answerDraft(id, 'discard'),
    dismiss: (id: number) => session.answerDraft(id, 'dismiss'),
    edit: (id: number, body: string) => session.editDraft(id, body),
    refresh: () => void session.refreshDrafts(),
  };

  // The room whose settings modal is open (null = closed).
  let settingsRoom = $state<ChatRoom | null>(null);
  // The room PATCH's 422 for a model, for the open settings modal.
  let settingsModelRefusal = $state<ModelRefusal | null>(null);
  $effect(() => {
    if (!settingsRoom) settingsModelRefusal = null;
  });
  let memoryRoom = $state<ChatRoom | null>(null);
  // The room whose "My notes" pane is open: the caller's private notes about
  // it. A separate slot from `memoryRoom` so the two panes never share a buffer.
  let notesRoom = $state<ChatRoom | null>(null);

  let sidebarOpen = $state(false);
  const drawer = createDrawerClose(
    () => sidebarOpen,
    () => (sidebarOpen = false),
  );
  onDestroy(drawer.cancel);
  /* The identity the root layout resolved, rather than a `/me` of this page's
     own (ISSUE-355). Derived rather than read once, because the layout swaps a
     cached identity for the live one when the connection returns. The generic
     labels are still the fallback for a record that carries neither. */
  const identity = getCurrentUser();
  const userName = $derived(identity.user.display_name || 'You');
  const botName = $derived(identity.user.bot_name || 'Istota');
  /* The two content hashes `/me` carries, for the two identities every
     transcript renders. `?? null` rather than left undefined: a backend that
     predates the field, or a cached record from one, then reads as "there is no
     picture" and asks for nothing, where undefined would mean "unknown" and put
     a bare request behind every row.

     One consequence of the `live` gate on `userId` below: on an offline cold
     boot the viewer's own turns fall back to the initial chip, because there is
     no id to build a URL with. That is deliberate rather than an oversight —
     the id under a guess is the wrong person's — and it is not a case for
     dropping the gate. */
  const userAvatar = $derived(identity.user.avatars?.user ?? null);
  const botAvatar = $derived(identity.user.avatars?.bot ?? null);
  /* Who is logged in, for the composer's draft key — and **only while the
     server has confirmed it**. `username` is the istota user id, the same value
     the server keys admin checks and workspace paths on, not a display handle.

     The `live` gate is what keeps this from writing into someone else's drawer.
     Offline the layout's record can be the last-user pointer's guess
     (ISSUE-354), and a draft key is a per-user storage key like any other: the
     chat store already refuses to write its cache or drain its queue under a
     guess, and `settleSeededUser` repairs the queue when a guess turns out
     wrong but knows nothing about drafts. Without the gate an offline draft
     would persist under the guessed id with nothing to collect it, and that
     person's next session would restore it into their own composer. Null until
     then, exactly as it was while this page fetched `/me` itself, and it turns
     non-null by itself the moment a retry reaches the server. */
  const userId = $derived(identity.live ? identity.user.username || null : null);
  let creatingRoom = $state(false);
  let newRoomField = $state<HTMLInputElement>();
  let newRoomName = $state('');
  let creatingIncognito = $state(false);
  let listEl: HTMLDivElement | undefined = $state();
  // The rows inside the scroller, apart from the composer reserve and fade. Its
  // size is what the content ResizeObserver below watches.
  let transcriptEl: HTMLDivElement | undefined = $state();
  // The docked composer floats over the transcript, so its height is a layout
  // input: it drives the transcript's bottom padding (keeping the newest message
  // clear of the pill) and the jump-to-latest offset. Measured rather than
  // guessed — the composer grows with attachments, error chips and wrapped text.
  let dockEl: HTMLDivElement | undefined = $state();
  let composerH = $state(0);

  const activeRoom = $derived($rooms.find((r) => r.id === $activeRoomId) ?? null);
  // The open room is bound to SMS or WhatsApp: read here, written on the
  // phone. The label is what the notice names. The server refuses a send
  // either way; hiding the composer is the courtesy, not the gate. Whether a
  // parked question's card says to answer by text is the task's own
  // `answeredByText`, not the room's: a park here may still be the bell's.
  const readOnlyPhone = $derived(
    activeRoom?.read_only && !activeRoom.email_thread
      ? activeRoom.phone_surface === 'whatsapp'
        ? 'WhatsApp'
        : activeRoom.phone_surface === 'email'
          ? 'email'
          : 'SMS'
      : null,
  );
  const readOnlyGroup = $derived(!!readOnlyPhone && !!activeRoom?.phone_group);
  // An email thread is a view of the mail: no composer and no reply-to, but a
  // parked question, a held draft and a failed task's retry are acted on here,
  // since none of them is a web turn.
  const readOnlyThread = $derived(!!activeRoom?.read_only && !!activeRoom.email_thread);
  // Archived by this user: read here, and written in only once it is unarchived,
  // which the server's 409 says as well.
  const archivedOpen = $derived(!inViewMode && !!activeRoom?.archived);
  // The last room was archived or removed, so there is nothing to write in.
  const noRoom = $derived($loaded && !inViewMode && $activeRoomId === null);

  // Who may be `@`-mentioned in the open room (ISSUE-578): its members by user
  // id, the viewer's own entry marked, and the bot's name. Only in a shared
  // room, which is where a mention says something; a private room's only
  // other reader is the bot. Keyed by room id so a slow fetch for the room
  // just left never paints its members onto the one just opened.
  let loadedMembers = $state<{ roomId: number; list: RoomMember[] } | null>(null);
  // Bumped when this viewer changes the membership, so the fetch runs again.
  let membersEpoch = $state(0);
  const sharedRoomId = $derived(!inViewMode && activeRoom?.shared ? activeRoom.id : null);
  $effect(() => {
    const id = sharedRoomId;
    void membersEpoch;
    // Read so any update to the room list asks again; within the cache's
    // lifetime that answers from memory, past it it refetches. Membership
    // changes made elsewhere reach this page no other way.
    void activeRoom;
    if (id == null) return;
    let live = true;
    loadRoomMembers(id).then((list) => {
      // The same cached array means nothing changed, and reassigning would
      // re-render every row's mentions for nothing.
      if (live && (loadedMembers?.roomId !== id || loadedMembers.list !== list)) {
        loadedMembers = { roomId: id, list };
      }
    });
    return () => {
      live = false;
    };
  });
  // One list for both readers: the transcript styles mentions from it and the
  // composer's `@` suggestions (ISSUE-580) offer it, so a suggestion always
  // inserts a name the transcript renders as a mention. `display` is for the
  // suggestion row only; the matcher never reads it.
  const mentionTargets = $derived.by((): MentionCandidate[] => {
    if (sharedRoomId == null || loadedMembers?.roomId !== sharedRoomId) return [];
    const list: MentionCandidate[] = loadedMembers.list.map((m) => ({
      name: m.user_id,
      display: m.display_name,
      self: m.user_id === userId,
    }));
    list.push({ name: botName });
    return list;
  });

  // A room whose host left answers nobody until a member claims it (D14).
  const hostLost = $derived(!!activeRoom?.policy && activeRoom.policy.host === null);
  // A room anyone in it switched off records and answers nothing (D8).
  const roomOff = $derived(activeRoom?.off ?? null);
  let claiming = $state(false);
  async function claimHost() {
    if (!activeRoom || claiming) return;
    claiming = true;
    try {
      await session.claimHost(activeRoom.id);
    } finally {
      claiming = false;
    }
  }

  // Where the composer holds unsent text (ISSUE-205). Scoped to the room's
  // token *and* the logged-in user: the room id is a recycled SQLite rowid, so
  // a deleted room's draft would land in whichever room takes its id next, and
  // a shared Talk room has one token across every member, so a bare token
  // would hand one person's half-written message to another on a browser
  // profile they take turns using. Null until both are known — the composer
  // then holds what is typed and carries it in once the key arrives.
  const draftKey = $derived(userId && activeRoom ? `${userId}:room:${activeRoom.token}` : null);
  // The store acks a send by room; the composer settles a draft by key. The
  // page owns the key's shape, so the translation belongs here — and it must
  // use the *acked* room rather than the open one, since a send can land after
  // the user has moved on and would otherwise settle the wrong room's draft.
  const settleSignal = $derived({
    n: $sendSettled.n,
    key: userId && $sendSettled.token ? `${userId}:room:${$sendSettled.token}` : null,
  });
  const busy = $derived($status === 'sending' || $status === 'streaming');
  // How many messages are waiting to send in the open room (ISSUE-238).
  //
  // Counted off the transcript rather than read from the store's queue map,
  // which is a plain Map and reactive to nothing: a queued row and its queue
  // entry are appended and removed in the same breath, so this is the same
  // number by a route Svelte can see. Scoped to the open room's token, since
  // the transcript can still be holding another room's stranded rows.
  const queuedHere = $derived(
    $messages.filter((m) => m.sendState === 'queued' && m.roomToken === activeRoom?.token).length,
  );
  // Past the cap the composer refuses with the reason on screen and keeps the
  // text in the field. The store refuses at the same cap on the way in, which
  // is the backstop under this rather than a substitute for it.
  //
  // Gated on `busy`, because that is the condition the cap itself is under:
  // `send()` only reaches `enqueueSend` while the room is not idle, so in an
  // idle room the same message takes the ordinary path and consults no cap.
  // Ungated, a room holding ten *held* rows — which is what a restored queue
  // looks like on every page load — refused every send in an idle room, with
  // a notice saying messages were waiting on a turn that was not running.
  const queueFull = $derived((busy || !$online) && queuedHere >= MAX_QUEUED_PER_ROOM);

  // The message the next send will cite. Held as the bare id, because that is
  // all the composer ever names and all the draft ever stores; the author
  // label and excerpt are looked up against the transcript below.
  let stagedReplyId = $state<number | null>(null);

  // Resolved live rather than at the moment of staging, and that is what makes
  // a drafted citation work at all: `selectRoom` empties `messages`
  // synchronously and only then awaits the history, so the composer's
  // draft-restore effect always fires against an empty transcript. A one-shot
  // resolve there returned null, cleared the chip, and the next draft flush
  // then erased the stored id — the whole round-trip was dead while its unit
  // tests passed, because they stub the resolver. Deriving instead means the
  // chip fills in as the page loads, and an id no longer in the window still
  // renders as a chip (the composer falls back to a generic label) rather than
  // silently dropping the user's citation.
  const stagedReply = $derived<MessageReply | null>(
    stagedReplyId == null ? null : (citationFor(stagedReplyId) ?? { msgId: stagedReplyId }),
  );

  /** Resolve a canonical id against the open transcript, capped for display. */
  function citationFor(msgId: number | null): MessageReply | null {
    if (msgId == null) return null;
    const m = $messages.find((x) => x.msgId === msgId);
    if (!m) return null;
    return {
      msgId,
      role: m.role,
      ...(m.role === 'user' && m.author ? { author: m.author } : {}),
      // Capped to what the server would send back, so the chip and the
      // reloaded quote are the same text rather than diverging for the life of
      // the session.
      excerpt: m.text.slice(0, REPLY_EXCERPT_CHARS),
    };
  }

  // A send whose cited parent turned out to be gone: the store took the row
  // off the transcript, so the text comes back here rather than being lost.
  let seenReturn = $state(0);
  $effect(() => {
    const r = $sendReturned;
    if (r.n === seenReturn) return;
    seenReturn = r.n;
    // Only into the room it was typed in. Leaving a room is not gated on
    // `busy`, so a 404 can land after a switch — and refilling then would put
    // one room's text, and its uploaded attachments, one Enter away from being
    // posted to another. Declining is not free: for an ordinary send the
    // stored draft holds the text but the composer will not restore it while
    // that send is unsettled, and a drained queue entry's draft was cleared at
    // submit, so nothing keeps a copy. A known residual (ISSUE-1229's note).
    if (r.token !== activeRoom?.token) return;
    // The citation comes back with the text where it has one. `editQueued` sets
    // it, and dropping it there would quietly turn an edited reply into an
    // ordinary message and send it without its parent. `returnSend` leaves it
    // unset, its premise being that the cited parent is gone; what is staged
    // now was staged after that send went (the composer clears its chip on
    // submit), for the text the user has started since, so it stays
    // (ISSUE-1229). The same for the thread link.
    const returnedReply = r.replyToMsgId ?? r.replyTo?.msgId ?? null;
    if (returnedReply != null) stagedReplyId = returnedReply;
    if (r.aboutRoom && r.token) {
      linkTarget = { room: r.token, about: r.aboutRoom, name: threadName(r.aboutRoom) };
    }
    returnedSend = { n: r.n, text: r.text, attachments: r.attachments };
  });
  let returnedSend = $state<{ n: number; text: string; attachments: ChatAttachment[] } | null>(
    null,
  );

  // Written by the composer: whether it holds the start of a message.
  let composerHoldsContent = $state(false);

  /**
   * Put a queued message back in the composer, unless the composer is in use.
   *
   * Edit fills the composer with the queued text, its chips and its citation,
   * so with something already there it would replace the next message with
   * nothing on screen saying so (ISSUE-1229). Refused with the reason instead,
   * a staged reply or thread link counting as the composer in use.
   */
  function editQueuedSend(cid: number) {
    if (composerHoldsContent || stagedReplyId != null || linkTarget) {
      notifyWarning('Send or clear what’s in the message box before editing a queued message.', {
        key: 'chat:queue-edit-refused',
      });
      return;
    }
    session.editQueued(cid);
  }

  // The email thread the next send is about, with no row to reply to: set by
  // "Discuss in private chat" on a mail card with no note (hidden email
  // threads, section 0c). Bound to the room it was set for, so leaving that
  // room clears it; never written to the draft store.
  let linkTarget = $state<{ room: string; about: string; name: string } | null>(null);
  $effect(() => {
    if (linkTarget && ($view !== 'room' || activeRoom?.token !== linkTarget.room)) {
      linkTarget = null;
    }
  });

  function threadName(token: string): string {
    return $rooms.find((r) => r.token === token)?.name ?? 'the email thread';
  }

  function openRoom(token: string) {
    if (get(rooms).some((room) => room.token === token)) {
      chatSel.push({ kind: 'room', room: token });
    } else {
      void session.selectRoomByToken(token);
    }
  }

  function discussInPrivate(discuss: MailDiscuss) {
    openRoom(discuss.room);
    linkTarget = { room: discuss.room, about: discuss.about, name: threadName(discuss.about) };
  }

  /** Stage a reply to the message on this transcript row. */
  function stageReply(cid: number) {
    const m = $messages.find((x) => x.cid === cid);
    stagedReplyId = m?.msgId ?? null;
  }

  function pushChatJump(selection: Extract<ChatSelection, { kind: 'room' }>) {
    const current = chatSel.current();
    if (
      current?.kind === 'room' &&
      current.room === selection.room &&
      current.task === selection.task &&
      current.msg === selection.msg
    ) {
      // Repeat the scroll even when this jump already owns the history entry.
      void applyChatSelection(selection);
    } else {
      chatSel.push(selection);
    }
  }

  /** Follow a rendered citation back to the message it names. */
  function jumpToCitedMessage(msgId: number) {
    const token = activeRoom?.token;
    if (token) pushChatJump({ kind: 'room', room: token, msg: msgId });
  }

  // The group whose room this is, whether its members are the group's or it was
  // handed over from Talk or WhatsApp.
  const roomGroup = $derived((activeRoom?.managed_by ?? activeRoom?.run_by)?.display_name ?? '');

  // The room's standing model default as a header badge — the canonical model
  // name (e.g. `claude-opus-4-8`), not the alias, so it's unambiguous. null
  // when the room has no default (or in a cross-room view).
  const modelBadge = $derived.by(() => {
    if (inViewMode || !activeRoom) return null;
    const { model, effort } = activeRoom;
    if (!model && !effort) return null;
    let label = model ?? 'default model';
    if (effort) label += ` · ${effort}`;
    return label;
  });

  // Display names for the brain kinds, so the badge below reads `Native`
  // rather than `claude_code`. Shares the session catalogue the composer
  // autocomplete already loads, so this costs no extra request.
  //
  // It can legitimately come back without the room's own kind in it: the list
  // is the operator's `room_selectable` allowlist and a room can be pinned to
  // a kind since dropped from it, and it is empty outright for a non-admin,
  // who can be in a pinned room without being able to write one. So the badge
  // falls back to the raw kind rather than hiding — the point is to say which
  // brain the room is on, and an unlabelled name still says it. A second copy
  // of the server's label map here would be the thing that drifts.
  //
  // `brainCatalogueLoaded` gates the badge rather than only the label: without
  // it the first paint renders the raw kind and then flips to the label a
  // microtask later, and the empty map is also indistinguishable from "this
  // user may not edit the pin", which the title below depends on telling apart.
  // The `.catch` is not decoration — `loadCatalogue` caches its promise for the
  // life of the session, so one rejection is permanent, and this is a bare
  // `void` where an unhandled rejection has nowhere to go.
  let brainLabels = $state<Record<string, string>>({});
  let brainCatalogueLoaded = $state(false);
  onMount(() => {
    void getSelectableBrains()
      .then((brains) => {
        brainLabels = Object.fromEntries(brains.map((b) => [b.kind, b.label]));
      })
      .catch(() => {})
      .finally(() => (brainCatalogueLoaded = true));
  });

  // Whether this user can actually change the pin. The server collapses "the
  // operator listed no kinds" and "you may not write one" into one empty list,
  // and `RoomSettings` gates its whole brain control on the same emptiness — so
  // an empty catalogue means the modal has no brain field, and a badge saying
  // `click to change` would promise an edit that is not there.
  const canEditBrain = $derived(Object.keys(brainLabels).length > 0);

  // The room's standing brain pin as a header badge, beside the model one. A
  // room with no pin shows nothing: it runs the deployment's own brain, which
  // is not an override and is the same answer in every unpinned room.
  const brainBadge = $derived.by(() => {
    if (inViewMode || !activeRoom || !brainCatalogueLoaded) return null;
    // Off the room row, which is server JSON rather than anything validated
    // here, and it is rendered as text on the fallback path.
    const kind = activeRoom.brain;
    if (!kind || typeof kind !== 'string') return null;
    return brainLabels[kind] ?? kind;
  });

  // Discord/Slack-style grouping: a message continues the previous author's
  // run (collapsing its avatar + header) when it's the same non-system author
  // within a short window.
  const GROUP_WINDOW_MS = 5 * 60 * 1000;
  function isContinuation(i: number): boolean {
    if (i <= 0) return false;
    const prev = transcriptRows[i - 1];
    const cur = transcriptRows[i];
    if (!prev || prev.role !== cur.role || cur.role === 'system') return false;
    // Each task's answer reads as its own message: a scheduled result can land
    // beside a live turn, and the task line that tells them apart is hover-only.
    if (cur.role === 'assistant' && prev.taskId !== cur.taskId) return false;
    // Same role is not the same author: a user row can be an email mirrored
    // into the room, and collapsing its header would hide the one thing that
    // says it wasn't the viewer.
    if (prev.author !== cur.author) return false;
    // The label is a display name and two members can share one; the id is who
    // they are. Collapsing across it would hang one person's run — and now
    // their face — over another's words.
    if (prev.authorId !== cur.authorId) return false;
    // Aggregate views interleave rooms: a room change always starts a fresh
    // group (the header carries the room chip).
    if (prev.roomToken !== cur.roomToken) return false;
    // A message that opens a new day starts a fresh group (full header) under
    // the day divider, even from the same author within the window.
    if (startsNewDay(transcriptRows, i, placed.moved)) return false;
    if (prev.createdAt && cur.createdAt) {
      const gap = new Date(cur.createdAt).getTime() - new Date(prev.createdAt).getTime();
      if (Number.isFinite(gap) && gap > GROUP_WINDOW_MS) return false;
    }
    return true;
  }

  // Day-divider support (ISSUE-127). Time-only stamps are ambiguous once
  // backfilled history lands older messages in a room; a divider row between
  // days resolves "is this today or last month" without stamping a full date on
  // every bubble. Day boundaries use the viewer's local timezone, not UTC, so
  // "Today" matches the user's clock.
  function dayLabel(iso: string): string {
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return '';
    const startOfDay = (x: Date) => new Date(x.getFullYear(), x.getMonth(), x.getDate());
    const today = startOfDay(new Date());
    const that = startOfDay(d);
    const days = Math.round((today.getTime() - that.getTime()) / 86400000);
    if (days === 0) return 'Today';
    if (days === 1) return 'Yesterday';
    if (days > 1 && days < 7) return d.toLocaleDateString([], { weekday: 'long' });
    const sameYear = d.getFullYear() === today.getFullYear();
    return d.toLocaleDateString(
      [],
      sameYear
        ? { month: 'short', day: 'numeric' }
        : { year: 'numeric', month: 'short', day: 'numeric' },
    );
  }

  onMount(() => {
    trustUrlRoom = true;
    const opening = chatSel.current();
    trustUrlRoom = false;
    session
      .init({
        userId: identity.live ? identity.user.username : null,
        room: opening?.kind === 'room' ? opening.room : null,
        view: opening?.kind === 'view' ? opening.view : null,
        confirmSession: identity.reload,
      })
      .then(() => {
        // `init` opened the room or view itself. A task or message named in it
        // is still to be found.
        const selection = chatSel.current();
        if (selection?.kind === 'room' && (selection.task ?? selection.msg) !== undefined) {
          void applyChatSelection(selection);
        }
        selectionReady = true;
      });
  });

  // Being offline, said once, in the notice band.
  //
  // It used to be a row inside the composer dock and then a `NoticeBanner` in
  // the shell's `extras` band. Both were wrong in the same direction: docked it
  // read as a caption on the text box, and as a banner it was a bordered card
  // costing ~55px of a phone's pane for one sentence of chrome. The band
  // overlays rather than reflows, so the transcript is exactly as long offline
  // as on — which is what a statement about the app, rather than about the
  // conversation, should cost.
  //
  // `sticky` is what makes a notice honest here. Connectivity is a condition,
  // not an event, and the three ways this file's own machinery takes an event
  // off screen — the navigation clear, the 30s handover, the queue trim — would
  // each retract it while the composer still could not reach anything. A sticky
  // notice is exempt from all three and still steps aside for events, so a
  // failed send is not stuck behind it.
  //
  // The effect is the whole lifecycle: `$settledOnline` going true is what takes
  // it down, so nothing can leave it up over a working connection. The settled
  // reading, because the plain one turns over with every request on a weak
  // connection and the notice came and went with it (ISSUE-1502).
  let offlineNoticeId: number | null = null;
  $effect(() => {
    if (!$settledOnline) {
      offlineNoticeId = notifyWarning('Offline — messages will send when you’re back.', {
        duration: 0,
        sticky: true,
        key: 'chat:offline',
      });
      return;
    }
    if (offlineNoticeId !== null) {
      dismissNotice(offlineNoticeId);
      offlineNoticeId = null;
    }
  });

  // Stop the active stream when leaving /chat so the EventSource / poll timer
  // doesn't linger; remounting re-subscribes from persisted events.
  onDestroy(() => {
    if (highlightTimer) clearTimeout(highlightTimer);
    // Sticky survives the navigation clear by design, so leaving /chat has to
    // take it down by hand — the sentence promises the send queue will drain,
    // and no other route has one to promise.
    if (offlineNoticeId !== null) dismissNotice(offlineNoticeId);
    session.teardown();
  });

  // Stick-to-bottom only when the user is already at the bottom (B1). A plain
  // (non-reactive) latch sampled by the scroll handler *before* the store grows
  // the DOM — recomputing it inside the post-update effect would read the
  // already-grown height and always look "not at bottom". Starts true so the
  // first load and new sends pin to the newest message.
  let atBottom = true;
  const BOTTOM_THRESHOLD = 64; // px slack counted as "at the bottom"
  const TOP_THRESHOLD = 160; // px from the top that triggers an older-page load

  // Reactive mirror of `atBottom` for the jump-to-latest affordance. Kept
  // separate from the (non-reactive) `atBottom` latch so reading it never makes
  // the bottom-pin effect re-run on scroll.
  let showJumpToLatest = $state(false);

  // The offset the last pin left behind.
  let pinnedTop = -1;

  function sampleAtBottom() {
    if (!listEl) return;
    // The scroll event of a pin can arrive after the rows have grown again. The
    // offset has not moved since, so nobody scrolled away from the bottom.
    if (atBottom && listEl.scrollTop === pinnedTop) return;
    atBottom = listEl.scrollHeight - listEl.scrollTop - listEl.clientHeight <= BOTTOM_THRESHOLD;
    showJumpToLatest = !atBottom;
  }

  function jumpToLatest() {
    if (!listEl) return;
    listEl.scrollTo({ top: listEl.scrollHeight, behavior: 'smooth' });
    atBottom = true;
    showJumpToLatest = false;
  }

  /**
   * Pin the transcript to its newest message.
   *
   * `repaint` is for the case where the scroller's whole content was just
   * replaced — a room or view switch. iOS Safari sometimes leaves that frame
   * unpainted: the DOM is there and the offset is right (the newest message
   * shows up exactly where it belongs the instant anything forces a repaint —
   * a swipe, or merely opening the rooms drawer), but the pane reads blank,
   * empty-state placeholder included. It only shows on rooms with enough
   * history to scroll, because only those move the offset at all — replacing
   * the content and jumping in the same frame is what loses the invalidation.
   *
   * So on those switches we make the scroll happen for real, across frames:
   * one pixel off the bottom, then back. Re-assigning the offset it already
   * holds would be a no-op and invalidate nothing, which is why this nudges
   * rather than just repeating the pin. Two frames at 1px is invisible, and it
   * doubles as a late correction if the composer or an image settled after the
   * first pin.
   */
  function pinToBottom(repaint = false) {
    if (!listEl || !atBottom) return;
    // A plain pin mid-settle would land between the nudge and its paint (a
    // resize observation is delivered after frame callbacks, before paint) and
    // put the offset back where it was, so the frame repaints nothing. The
    // settle's last frame pins to the final height anyway.
    if (!repaint && settling) return;
    listEl.scrollTop = listEl.scrollHeight;
    pinnedTop = listEl.scrollTop;
    if (!repaint || typeof requestAnimationFrame === 'undefined') return;
    // Until the last frame lands, a scroll event reports an offset the pin is
    // about to overwrite, so `onScroll` neither samples nor pages on it.
    const current = settles.next();
    settling = true;
    const settle = () => {
      if (current()) settling = false;
    };
    requestAnimationFrame(() => {
      if (!listEl || !current()) return settle();
      // Relative to the max *scroll offset*, not scrollHeight: scrollHeight - 1
      // clamps straight back to the bottom on any scroller taller than a pixel,
      // so it would leave the offset unchanged and repaint nothing.
      const maxTop = listEl.scrollHeight - listEl.clientHeight;
      if (maxTop <= 1) return settle(); // nothing to scroll, so nothing was jumped
      listEl.scrollTop = maxTop - 1;
      requestAnimationFrame(() => {
        if (listEl && current()) {
          listEl.scrollTop = listEl.scrollHeight;
          pinnedTop = listEl.scrollTop;
        }
        settle();
      });
    });
  }
  let settling = false;
  const settles = latest();

  async function onScroll() {
    if (!listEl) return;
    clearActivation();
    seenWatch?.recheck();
    // A switch's settle pin is still moving the viewport. On iOS WebKit the
    // offset this event reads can be the one a dropped write left behind, part
    // way up the new transcript, and paging from there would prepend a page
    // and anchor the viewport to it (ISSUE-560).
    if (settling) return;
    sampleAtBottom();
    // Near the top with older history available → fetch the previous page and
    // restore the scroll anchor so the viewport stays put (scroll-anchored
    // prepend). The store's loadingOlder guard makes this re-entrancy-safe.
    if (listEl.scrollTop <= TOP_THRESHOLD && $hasMore && !$loadingOlder) {
      const prevHeight = listEl.scrollHeight;
      const prevTop = listEl.scrollTop;
      // Only a page prepended into this transcript moves it. A page dropped
      // because the room changed under the fetch leaves `prevHeight` naming a
      // transcript that is no longer on screen.
      const prepended = await session.loadOlder();
      if (!prepended) return;
      await tick();
      if (listEl) listEl.scrollTop = listEl.scrollHeight - prevHeight + prevTop;
    }
  }

  // Touch surrogate for hover (the per-message metadata + star). A touch device
  // has no hover, and iOS Safari's synthesized one sticks: it clears the pseudo
  // class only on the next tap, so every row tapped in a run kept its star
  // showing. One activated row instead — a mouse pointer is left alone, it has
  // real hover. Rules in tapActivation.ts; this owns the state and the clears.
  let activeCid: Activation = $state(null);
  let tapStart: PointerSample | null = null;

  function onListPointerDown(e: PointerEvent) {
    if (e.pointerType === 'mouse') return;
    tapStart = { x: e.clientX, y: e.clientY, t: e.timeStamp };
  }

  function onListPointerUp(e: PointerEvent) {
    if (e.pointerType === 'mouse') return;
    const start = tapStart;
    tapStart = null;
    // A scroll flick also ends with a pointerup over a row, and a long press is
    // a text selection. Neither activates.
    if (!start || !isTap(start, { x: e.clientX, y: e.clientY, t: e.timeStamp })) return;
    const next = nextActivation(e.target as Element | null, activeCid);
    if (next !== UNCHANGED) activeCid = next;
  }

  // Everything that ends an activation without a tap on the list. Scrolling
  // carries the row off-screen (and starts as a touch on it, so it would
  // otherwise stay lit), and a tap anywhere else on the page — composer,
  // sidebar, header — is the user moving on. Capture phase so a handler that
  // stops propagation can't strand it.
  function clearActivation() {
    if (activeCid !== null) activeCid = null;
  }

  // Last pointer to touch the page. `@media (hover: hover)` is the first line of
  // defence against synthesized hover, but it answers for the device, not the
  // gesture: a touchscreen laptop or an iPad with a trackpad reports hover, and
  // a finger on one of those still leaves a sticky :hover behind. So the rows
  // also defer to what was last used, and hover reveals go quiet after a touch.
  let pointerIsTouch = $state(false);

  $effect(() => {
    const onDocPointerDown = (e: PointerEvent) => {
      pointerIsTouch = e.pointerType !== 'mouse';
      if (!pointerIsTouch) return;
      const t = e.target as Node | null;
      if (t && listEl?.contains(t)) return; // list taps are the list's own business
      clearActivation();
    };
    document.addEventListener('pointerdown', onDocPointerDown, true);
    return () => document.removeEventListener('pointerdown', onDocPointerDown, true);
  });

  // Leaving the room takes the activation with it — the rows it referred to are
  // gone, and a cid from the old transcript could collide with one in the new.
  $effect(() => {
    $activeRoomId;
    $view;
    activeCid = null;
  });

  // A room / view switch replaces the transcript wholesale, so the next
  // non-empty render is a fresh conversation that opens at its newest message —
  // wherever the user happened to be scrolled in the room they left. Without
  // the latch reset, leaving a room mid-history skipped the pin entirely and the
  // new room opened at the top of its first page. Plain (non-reactive) lets, so
  // neither this effect nor the one below re-runs on them.
  let switchPending = false;
  $effect(() => {
    $activeRoomId;
    $view;
    switchPending = true;
    atBottom = true;
  });

  // What the transcript's `{#each}` walks. Not `$messages` itself: over a store
  // Svelte redraws every row on each emission, while over a derived a row whose
  // object is unchanged is left alone.
  // The Starred pane keeps a starred note's own row, which is what was starred.
  const placed = $derived(
    $view === 'starred'
      ? { rows: $messages, read: undefined, moved: undefined }
      : placeSteerNotes($messages),
  );
  const transcriptRows = $derived(placed.rows);

  // Auto-scroll to the newest message when the list changes — but only if we
  // were at the bottom before the change (a streamed delta, a new send, a
  // notification append while reading the latest). A scroll-up prepend leaves
  // atBottom false, so the anchor restore in onScroll owns the viewport instead.
  $effect(() => {
    const msgs = $messages;
    // Content after a switch: pin with the repaint pass. The empty render the
    // switch passes through doesn't count — it has nothing to paint and no
    // offset to lose. A room held in memory has no such render: its rows arrive
    // with the new `$activeRoomId`, and the effect above, declared first, has set
    // the flag by the time this one reads it. Nor does the cached tail `loadHistory` paints first: it
    // gets the repaint pass too, but the server page replaces every row a
    // moment later, and that is the larger swap. Consumed there, the latch left
    // the server paint a plain pin, which iOS WebKit drops, and the room opened
    // at the cached tail's bottom, part way up the full page (ISSUE-560).
    // Read untracked: the flag and the rows change together, and one run is
    // enough.
    // Consumed ahead of the `atBottom` gate, so a reader who scrolled up during
    // a slow load does not carry the latch into their next unrelated append. A
    // room left on the cache by a failed fetch keeps it until the next paint off
    // the wire, which costs its offline appends a 1px nudge each.
    const afterSwitch = switchPending && msgs.length > 0;
    if (afterSwitch && !get(offlineTranscript)) switchPending = false;
    if (!atBottom) return;
    tick().then(() => pinToBottom(afterSwitch));
  });

  // Anything that grows the rows after they rendered, while the reader is at
  // the bottom, walks the newest message off the fold, and the effect on
  // `$messages` cannot see it: an image decoding without a `#w=&h=` size hint
  // (`loading="lazy"` starts the fetch just as its box nears the viewport), a
  // table wrapper measuring itself, a web font swapping in, and a room
  // switch's server page whose plain pin WebKit dropped. One observer on the
  // rows covers them all. Re-pinning an offset already at the bottom is a
  // no-op, so the callback firing for growth the pin already absorbed costs
  // nothing.
  $effect(() => {
    const el = transcriptEl;
    if (!el || typeof ResizeObserver === 'undefined') return;
    const ro = new ResizeObserver(() => {
      if (atBottom) pinToBottom();
    });
    ro.observe(el);
    return () => ro.disconnect();
  });

  // Track the docked composer's height. The transcript reserves it as bottom
  // padding *inside* the scroller, so scrollHeight already accounts for it and
  // the bottom-pin below stays plain `scrollTop = scrollHeight` — no offset
  // arithmetic. What does need handling is the composer growing (or the dock
  // disappearing in an aggregate view) while pinned: the reserved band changes
  // under a viewport that was at the bottom, so re-pin after each measurement.
  $effect(() => {
    if (!dockEl) {
      composerH = 0;
      return;
    }
    const el = dockEl;
    const measure = () => {
      composerH = el.offsetHeight;
      if (atBottom) tick().then(() => pinToBottom());
    };
    measure();
    // jsdom has no ResizeObserver; the one-shot measure above is enough there.
    if (typeof ResizeObserver === 'undefined') return;
    const ro = new ResizeObserver(measure);
    ro.observe(el);
    return () => ro.disconnect();
  });

  // Jump-to-response: the store resolves a search result to a transcript cid
  // and bumps `scrollTarget`; here we do the DOM scroll + a transient highlight
  // pulse. The nonce makes a repeated jump to the same row re-fire.
  let highlightTimer: ReturnType<typeof setTimeout> | undefined;
  $effect(() => {
    const t = $scrollTarget;
    if (!t) return;
    tick().then(() => {
      // A steer note the model got has no row, only a block in its turn.
      const el = listEl?.querySelector(
        `[data-cid="${t.cid}"], [data-note-cid="${t.cid}"]`,
      ) as HTMLElement | null;
      if (!el) return;
      // The row just paged in / room just switched — don't let the
      // stick-to-bottom effect fight the jump. The jump target is centered
      // (off the bottom), so reveal the jump-to-latest affordance; a real
      // scroll event re-samples if it happens to land at the bottom.
      atBottom = false;
      showJumpToLatest = true;
      settles.invalidate();
      settling = false;
      // The Unread pane opening at its oldest row (read on view): nothing was
      // searched for, so nothing is highlighted.
      if (t.block === 'start') {
        el.scrollIntoView({ behavior: 'instant', block: 'start' });
        return;
      }
      // A long smooth scroll can still report the old bottom before moving,
      // which lets the resize pin cancel the jump. Move atomically instead.
      el.scrollIntoView({ behavior: 'instant', block: 'center' });
      el.classList.add('jump-highlight');
      if (highlightTimer) clearTimeout(highlightTimer);
      highlightTimer = setTimeout(() => el.classList.remove('jump-highlight'), 2000);
    });
  });

  // Read on view: an unread row of an aggregate pane counts as seen once half
  // of it, or half the scroller for a row taller than that, has been on screen
  // for the dwell with the tab visible. The dwell keeps a fast flick through
  // All from marking everything it passes. The store decides what seen does.
  const SEEN_DWELL_MS = 500;
  const SEEN_SHARE = 0.5;
  const SEEN_THRESHOLDS = [0, 0.5, 1];

  type SeenWatch = {
    sync: () => void;
    recheck: () => void;
    visibilityChanged: () => void;
    stop: () => void;
  };
  let seenWatch: SeenWatch | null = null;

  function seenEnough(visible: number, rowHeight: number, scrollerHeight: number): boolean {
    if (visible <= 0) return false;
    return visible >= rowHeight * SEEN_SHARE || visible >= scrollerHeight * SEEN_SHARE;
  }

  function watchSeenRows(root: HTMLElement): SeenWatch {
    const observed = new Map<number, Element>();
    const inView = new Map<number, Element>();
    const enough = new Set<number>();
    const timers = new Map<number, ReturnType<typeof setTimeout>>();

    function cancel(cid: number) {
      const timer = timers.get(cid);
      if (timer === undefined) return;
      clearTimeout(timer);
      timers.delete(cid);
    }
    function arm(cid: number) {
      if (timers.has(cid) || document.visibilityState !== 'visible') return;
      timers.set(
        cid,
        setTimeout(() => {
          timers.delete(cid);
          session.noteSeen(cid);
        }, SEEN_DWELL_MS),
      );
    }
    function judge(cid: number, ok: boolean) {
      if (ok) {
        enough.add(cid);
        arm(cid);
      } else {
        enough.delete(cid);
        cancel(cid);
      }
    }
    function forget(cid: number, el: Element) {
      io.unobserve(el);
      observed.delete(cid);
      inView.delete(cid);
      judge(cid, false);
    }

    const io = new IntersectionObserver(
      (entries) => {
        for (const entry of entries) {
          const cid = Number((entry.target as HTMLElement).dataset.cid);
          if (observed.get(cid) !== entry.target) continue;
          if (entry.isIntersecting) inView.set(cid, entry.target);
          else inView.delete(cid);
          const scroller = entry.rootBounds?.height ?? root.clientHeight;
          judge(
            cid,
            entry.isIntersecting &&
              seenEnough(entry.intersectionRect.height, entry.boundingClientRect.height, scroller),
          );
        }
      },
      { root, threshold: SEEN_THRESHOLDS },
    );

    return {
      // Watch the unread rows on screen now: paging, a streamed row, and a
      // flush response clearing `unread` all change the set.
      sync() {
        const unread = new Set(
          get(messages)
            .filter((m) => m.unread === true)
            .map((m) => m.cid),
        );
        for (const [cid, el] of observed) {
          if (!unread.has(cid) || !el.isConnected) forget(cid, el);
        }
        for (const el of root.querySelectorAll<HTMLElement>('[data-cid]')) {
          const cid = Number(el.dataset.cid);
          if (!unread.has(cid) || observed.has(cid)) continue;
          observed.set(cid, el);
          io.observe(el);
        }
      },
      // A row taller than the scroller can pass half the scroller between two
      // of the observer's thresholds, so a scroll measures those by hand.
      recheck() {
        const box = root.getBoundingClientRect();
        for (const [cid, el] of inView) {
          const rect = el.getBoundingClientRect();
          if (rect.height <= box.height) continue;
          const visible = Math.min(rect.bottom, box.bottom) - Math.max(rect.top, box.top);
          judge(cid, seenEnough(visible, rect.height, box.height));
        }
      },
      // Hidden stops every dwell; visible starts one for each row still on
      // screen, from zero.
      visibilityChanged() {
        if (document.visibilityState === 'visible') {
          for (const cid of enough) arm(cid);
          return;
        }
        for (const timer of timers.values()) clearTimeout(timer);
        timers.clear();
      },
      stop() {
        io.disconnect();
        for (const timer of timers.values()) clearTimeout(timer);
        timers.clear();
        observed.clear();
        inView.clear();
        enough.clear();
      },
    };
  }

  $effect(() => {
    const root = listEl;
    // A pane switch (All to Unread) starts a fresh watch.
    void $view;
    if (!root || !inViewMode || !$readOnView) return;
    if (typeof IntersectionObserver === 'undefined') return;
    const watch = watchSeenRows(root);
    seenWatch = watch;
    tick().then(() => {
      if (seenWatch === watch) watch.sync();
    });
    return () => {
      watch.stop();
      if (seenWatch === watch) seenWatch = null;
    };
  });

  $effect(() => {
    void $messages;
    const watch = seenWatch;
    if (!watch) return;
    tick().then(() => {
      if (seenWatch === watch) watch.sync();
    });
  });

  // Seen ids wait a second before they are posted; a page going away cannot
  // wait. Leaving the pane flushes in the store.
  $effect(() => {
    const onVisibility = () => {
      seenWatch?.visibilityChanged();
      if (document.visibilityState === 'hidden') session.flushSeen({ keepalive: true });
    };
    const onPageHide = () => session.flushSeen({ keepalive: true });
    document.addEventListener('visibilitychange', onVisibility);
    window.addEventListener('pagehide', onPageHide);
    return () => {
      document.removeEventListener('visibilitychange', onVisibility);
      window.removeEventListener('pagehide', onPageHide);
    };
  });

  function selectRoom(id: number) {
    drawer.run(() => {
      const room = get(rooms).find((room) => room.id === id);
      if (room) chatSel.push({ kind: 'room', room: room.token });
    });
  }

  // The notes panes are siblings of Settings rather than buttons inside it:
  // each is a full-width markdown editor, and opening one modal from another
  // is a shape nothing else in this frontend uses.
  function roomMenu(room: ChatRoom) {
    return roomMenuItems(room, {
      settings: () => (settingsRoom = room),
      memory: () => (memoryRoom = room),
      notes: () => (notesRoom = room),
      toggleListed: () => void toggleListed(room),
      setArchived: () => void setArchived(room, !room.archived),
    });
  }

  // The notice on screen and the room its Undo brings back: only ever the last
  // one archived, and gone once that room is back.
  let undoable: { room: number; notice: number } | null = null;

  async function setArchived(room: ChatRoom, archive: boolean) {
    if (!(await session.setRoomArchived(room.id, archive))) return;
    if (undoable && (archive || undoable.room === room.id)) {
      dismissNotice(undoable.notice);
      undoable = null;
    }
    if (!archive) return;
    const notice = notifySuccess('Room archived', {
      action: { label: 'Undo', run: () => void setArchived(room, false) },
    });
    undoable = { room: room.id, notice };
  }

  /** The sidebar's own new-room field, in the drawer where the sidebar is one. */
  async function startNewRoom() {
    sidebarOpen = true;
    creatingRoom = true;
    await tick();
    // `autofocus` gives way to the button that was clicked, which keeps focus.
    newRoomField?.focus();
  }

  async function toggleListed(room: ChatRoom) {
    try {
      await session.updateRoomSettings(room.id, { listed: !room.listed });
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Couldn’t move the room.', {
        key: 'chat:room-listed',
      });
    }
  }

  function selectView(v: ChatPane) {
    drawer.run(() => chatSel.push({ kind: 'view', view: v }));
  }

  // Mark every room read (header chip). Confirmed like the feeds equivalent —
  // it's a bulk, not-really-undoable cursor advance.
  let confirmMarkAllRead = $state(false);

  async function performMarkAllRead() {
    confirmMarkAllRead = false;
    await session.markAllRead();
  }

  // Per-message delete. The message component only offers the affordance; the
  // confirm lives here so the whole page has one dialog rather than one per
  // transcript row, and so the delete button sitting next to Copy in the same
  // small row can't remove a message on a single mistap.
  let confirmDeleteMessage = $state(false);
  let pendingDeleteCid: number | null = null;

  function askDeleteMessage(cid: number) {
    pendingDeleteCid = cid;
    confirmDeleteMessage = true;
  }

  // Re-send a message whose send never landed. Unconfirmed, unlike delete: the
  // action the user is repeating is the one they already asked for, and the
  // failed row is the only place that message still exists.
  //
  // Offered in the live room only. An aggregate view is a read-only pane with
  // no composer, so re-sending from one would post into a room the user isn't
  // looking at.
  function retryFailedSend(cid: number) {
    atBottom = true;
    showJumpToLatest = false;
    // Caught rather than `void`: the store guards its own body, but a rejection
    // reaching an un-awaited caller is the shape of the bug this whole change
    // is about — silence where a failure should have been reported.
    session.retrySend(cid).catch(() => notifyError('Couldn’t retry that message.'));
    tick().then(() => pinToBottom());
  }

  // Re-run a failed or cancelled turn's task (ISSUE-631). The new turn comes in
  // over the room stream, so this only has to follow the transcript down.
  function retryFailedTask(cid: number, mode: 'retry' | 'resume') {
    atBottom = true;
    showJumpToLatest = false;
    session.retryTask(cid, mode).catch(() => notifyError('Couldn’t retry that task.'));
    tick().then(() => pinToBottom());
  }

  /**
   * Release a held queued message (ISSUE-238).
   *
   * Only the head of the room's queue can actually go, so releasing one behind
   * a held entry marks it ready and sends nothing until its turn comes round —
   * which is why this reports no failure of its own beyond a rejection.
   */
  function releaseQueuedSend(cid: number) {
    atBottom = true;
    showJumpToLatest = false;
    // Caught for the same reason `retryFailedSend` catches: the store guards
    // its own body, and a rejection reaching an un-awaited caller is silence
    // where a failure should have been reported.
    session.releaseQueued(cid).catch(() => notifyError('Couldn’t send that message.'));
    tick().then(() => pinToBottom());
  }

  // Named only when the room really is Talk-bound: a delete that reaches into
  // Nextcloud Talk is a materially bigger action than one that doesn't, and
  // saying so unconditionally would be a warning about something that isn't
  // going to happen in a web-only room.
  const deleteReachesTalk = $derived(!!activeRoom?.talk_token);

  async function performDeleteMessage() {
    const cid = pendingDeleteCid;
    confirmDeleteMessage = false;
    pendingDeleteCid = null;
    if (cid == null) return;
    await session.deleteMessage(cid);
  }

  async function createRoom() {
    const name = newRoomName.trim();
    if (!name) return;
    newRoomName = '';
    creatingRoom = false;
    await session.newRoom(name);
    sidebarOpen = false;
  }

  async function createIncognitoRoom(name: string) {
    await session.newRoom(name, { incognito: true });
    sidebarOpen = false;
  }

  async function saveRoomSettings(patch: RoomPatch) {
    if (!settingsRoom) return;
    // A refusal (a setting only the host may change) keeps the modal open
    // with the server's reason, rather than closing as though it had saved.
    settingsModelRefusal = null;
    try {
      await session.updateRoomSettings(settingsRoom.id, patch);
    } catch (e) {
      // A refused model is a field error: shown beside the model, with the
      // server's candidates, rather than as a notice.
      const refusal = patch.model !== undefined ? modelRefusalOf(e) : null;
      if (refusal) {
        settingsModelRefusal = refusal;
        return;
      }
      notifyError(e instanceof Error ? e.message : 'Couldn’t save the room settings.', {
        key: 'chat:room-settings',
      });
      return;
    }
    settingsRoom = null;
  }

  // Left from the members pane. The server already removed the member and
  // their handle, so the room delete answers "gone" and drops it locally.
  async function leftRoom() {
    const id = settingsRoom?.id;
    settingsRoom = null;
    if (id != null) await session.deleteRoom(id);
  }

  // Membership changed in the settings modal: whether the room is shared, and
  // with it the policy the modal shows, comes from the listing.
  async function membersChanged() {
    const id = settingsRoom?.id;
    if (id != null) {
      dropRoomMembers(id);
      membersEpoch++;
    }
    await session.refreshRooms();
    if (id != null) settingsRoom = $rooms.find((r) => r.id === id) ?? null;
  }

  // A delete and a leave both arrive here.
  async function deleteRoom() {
    if (!settingsRoom) return;
    const id = settingsRoom.id;
    const token = settingsRoom.token;
    settingsRoom = null;
    await session.deleteRoom(id);
    // A room that is gone from the list can never be typed into again, and
    // nothing else collects its draft short of the 30-day TTL. Dropped after
    // the delete rather than before, so a refused delete keeps the text.
    //
    // The composer flushes on its way out of a room, but it is switched away
    // by the store's own reselect *during* the await above — so by now the
    // stored draft is already the final one and this is the last word on it.
    if (userId) {
      dropDraft(`${userId}:room:${token}`);
      // And whatever was waiting to be sent into it. The store drops the room's
      // in-memory queue on its way out, but only while the room is still in
      // `$rooms` to be looked up by id — this holds the token captured before
      // the delete, so it is the half that cannot miss.
      dropQueue(`${userId}:room:${token}`);
    }
  }

  async function promoteRoom() {
    if (!settingsRoom) return;
    const id = settingsRoom.id;
    await session.promoteRoom(id);
    // Reflect the new binding in the open modal (button → "On Talk").
    settingsRoom = $rooms.find((r) => r.id === id) ?? null;
  }
</script>

{#snippet refusedLoad()}
  <Icon icon={TriangleAlert} size="xl" />
  <p role="alert">This room's messages could not be loaded.</p>
  <Button onclick={() => session.reloadRoom()}>Try again</Button>
{/snippet}

{#snippet roomOffNotice(off: RoomOffView)}
  <!-- The room's current state, as the transcript's last row rather than a
       banner over it: nothing is recorded while the room is off, so this is
       what follows the last message. Rendered from the listing, not stored,
       since who has agreed changes without a new message. -->
  <div class="room-off-row" role="status">
    <span class="room-off-title"><Icon icon={PowerOff} size="sm" /> This room is switched off</span>
    <p>
      {describeRoomOff(off)} Nothing said here is recorded or answered.
      {#each codeSpans(off.way_back) as part, i (i)}{#if part.code}<code>{part.text}</code
          >{:else}{part.text}{/if}{/each}
    </p>
  </div>
{/snippet}

<!-- insetBottom={false}: the Composer holds the bottom safe-area inset itself, so
     its fill reaches the screen edge while its controls stay above the indicator. -->
<AppShell insetBottom={false}>
  {#snippet header()}
    <ShellHeader
      title={inViewMode ? VIEW_LABELS[$view as ChatPane] : activeRoom ? activeRoom.name : 'Chat'}
      onTitleClick={() => (sidebarOpen = !sidebarOpen)}
      titleActionLabel="open rooms"
    >
      {#snippet afterTitle()}
        {#if !inViewMode && activeRoom?.phone_surface}
          <span
            class="header-phone"
            role="img"
            title={phoneRoomTitle(activeRoom)}
            aria-label={phoneRoomTitle(activeRoom)}
          >
            <PhoneSurfaceIcon
              surface={activeRoom.phone_surface}
              group={isWhatsAppGroup(activeRoom)}
            />
          </span>
        {/if}
        {#if !inViewMode && activeRoom?.incognito}
          <span
            class="header-shared"
            role="img"
            title={INCOGNITO_ROOM_TITLE}
            aria-label={INCOGNITO_ROOM_TITLE}
          >
            <Icon icon={EyeOff} size="sm" />
          </span>
        {/if}
        {#if !inViewMode && activeRoom?.shared}
          <!-- The sidebar marks this too, but it is closed most of the time on
               a phone, and who reads a message is what a sender needs before
               typing. -->
          <span
            class="header-shared"
            role="img"
            title={sharedRoomTitle(activeRoom)}
            aria-label={sharedRoomTitle(activeRoom)}
          >
            <Icon icon={Users} size="sm" />
          </span>
        {/if}
        {#if !inViewMode && roomGroup}
          <span class="header-group">
            <Badge
              size="sm"
              tone="subtle"
              uppercase={false}
              class="group-label"
              title={`Room of the group ${roomGroup}`}
              ><span class="truncate">{roomGroup}</span></Badge
            >
          </span>
        {/if}
      {/snippet}
      {#snippet leading()}
        <SidebarToggle
          open={sidebarOpen}
          label="Rooms"
          count={mainRooms.length}
          onclick={() => (sidebarOpen = !sidebarOpen)}
        />
      {/snippet}
      {#snippet nav()}
        {#if brainBadge || modelBadge}
          <span class="room-badges">
            {#if brainBadge}
              {#if canEditBrain}
                <Chip
                  size="xs"
                  class="model-badge brain-badge"
                  title="Room brain — click to change"
                  onclick={() => activeRoom && (settingsRoom = activeRoom)}>{brainBadge}</Chip
                >
              {:else}
                <Badge
                  tone="subtle"
                  uppercase={false}
                  class="model-badge brain-badge brain-badge-static"
                  title="Room brain">{brainBadge}</Badge
                >
              {/if}
            {/if}
            {#if modelBadge}
              <Chip
                size="xs"
                class="model-badge"
                title="Room model default — click to change"
                onclick={() => activeRoom && (settingsRoom = activeRoom)}>{modelBadge}</Chip
              >
            {/if}
          </span>
        {/if}
      {/snippet}
      {#snippet tools()}
        <Chip icon onclick={() => (confirmMarkAllRead = true)} title="Mark all rooms as read">
          <Icon icon={CheckCheck} size="sm" />
        </Chip>
      {/snippet}
    </ShellHeader>
  {/snippet}

  {#snippet sidebar()}
    {#snippet roomRow(room: ChatRoom)}
      {@const unreadCount = room.unread_count ?? 0}
      {@const unread = unreadCount > 0 && room.id !== $activeRoomId}
      {@const waiting = room.id === $activeRoomId ? 0 : ($queuedCounts[room.token] ?? 0)}
      {@const tint = roomColorVar(room.color)}
      {#snippet roomIcon()}<RoomGlyph {room} />{/snippet}
      {#snippet roomCounts()}
        {#if unread}
          <CountPill count={unreadCount} title={`${unreadCount} unread`} />
        {/if}
        <!-- What has not gone out of this room yet (ISSUE-202). The
								     drain runs for the room on screen only, so for every other
								     room this badge is the whole of the affordance: it says
								     which one to open for what is in it to go. Not drawn for
								     the open room, like the unread pill above it, where the
								     rows themselves are the count. Held entries are in it —
								     they also need this room opened — which is why the title
								     says "not sent yet" rather than promising they will send
								     on their own. Muted, because nothing has arrived and
								     nothing has gone wrong: it is a state the user put there. -->
        {#if waiting > 0}
          <CountPill count={waiting} tone="muted" title={`${waiting} not sent yet`} />
        {/if}
      {/snippet}
      <!-- The tint washes the whole row, kebab included, and mixes into the
           row's hover and active fills (ISSUE-433). -->
      <ListRow
        class="room-row"
        active={room.id === $activeRoomId}
        tint={tint ?? undefined}
        onclick={() => selectRoom(room.id)}
        icon={roomIcon}
        badge={unread || waiting > 0 ? roomCounts : undefined}
      >
        <span class="room-name" class:unread>{room.name}</span>
        {#snippet trailing()}
          <KebabMenu ariaLabel="Room actions" items={roomMenu(room)} />
        {/snippet}
      </ListRow>
    {/snippet}

    <Sidebar
      title="Rooms"
      count={mainRooms.length}
      open={sidebarOpen}
      onClose={() => (sidebarOpen = false)}
    >
      <!-- Cross-room views, above the rooms list (mirrors the feeds sidebar's
			     All / Unread / Starred entries). Selecting one deselects the room. -->
      <ViewFilters
        current={$view !== 'room' ? $view : archivedOpen ? 'archived' : null}
        href={(v) => `${base}/chat/?view=${v}`}
        onselect={selectView}
        unread={unreadTotal}
        starred={starredTotal}
        archived={archived.length}
      />

      <!-- Sits with the rooms list it adds to, below the cross-room views. -->
      <div class="room-new">
        {#if creatingRoom}
          <!-- svelte-ignore a11y_autofocus -->
          <Input
            bind:value={newRoomName}
            bind:ref={newRoomField}
            aria-label="New room name"
            placeholder="Room name…"
            autofocus
            onkeydown={(e) => {
              // Not the Enter that commits an input-method candidate — this is
              // a free-form name field, so that is exactly where someone types
              // CJK and would get a room named after a half-finished word.
              if (e.key === 'Enter' && !isImeComposing(e)) createRoom();
              if (e.key === 'Escape') {
                creatingRoom = false;
                newRoomName = '';
              }
            }}
            onblur={() => {
              if (!newRoomName.trim()) creatingRoom = false;
            }}
          />
        {:else}
          <div class="room-add-row">
            <button class="room-add" onclick={() => (creatingRoom = true)} type="button">
              <Icon icon={Plus} size="sm" /> New room
            </button>
            <IconButton
              icon={EyeOff}
              label="New incognito room"
              title="New incognito room"
              onclick={() => (creatingIncognito = true)}
            />
          </div>
        {/if}
      </div>

      <div class="room-list-main">
        {#each mainRooms as room (room.id)}
          {@render roomRow(room)}
        {/each}
      </div>

      <!-- Email threads the user has not listed. Collapsed, with a count and
			     no unread pill: the note in the private room is the signal. -->
      {#if hiddenRooms.length > 0}
        <div class="room-list-threads">
          <CategoryGroup
            label="Email threads"
            count={hiddenRooms.length}
            collapsible
            defaultOpen={false}
            storageKey={THREADS_KEY}
            bind:open={threadsOpen}
          >
            {#each hiddenRooms as room (room.id)}
              {@render roomRow(room)}
            {/each}
          </CategoryGroup>
        </div>
      {/if}
    </Sidebar>
  {/snippet}

  <div class="chat-pane" style:--composer-h="{composerH}px">
    {#if hostLost && !inViewMode}
      <div class="room-notice">
        <Alert title="This room has no host" variant="warn" collapsed={false}>
          <p>
            Its host left, so nobody is answered here and its settings cannot change until a member
            claims it. Whoever claims it is who guests' turns run on behalf of.
          </p>
          <Button size="sm" loading={claiming} loadingLabel="Claiming…" onclick={claimHost}>
            Claim this room
          </Button>
        </Alert>
      </div>
    {/if}
    {#if $view === 'archived' && $loaded}
      <ArchivedRooms
        rooms={archived}
        menu={roomMenu}
        onOpen={selectRoom}
        onUnarchive={(room) => void setArchived(room, false)}
      />
    {:else if noRoom}
      <EmptyState title="No room is open" actionLabel="New room" onaction={startNewRoom}>
        {#if mainRooms.length}
          Choose one from the list, or start a new one.
        {:else if archived.length}
          Start a new one, or unarchive a room.
        {:else}
          Start a new one.
        {/if}
      </EmptyState>
    {:else}
      <div class="messages-wrap">
        <div
          class="messages"
          bind:this={listEl}
          role="log"
          aria-live="polite"
          onscroll={onScroll}
          onpointerdown={onListPointerDown}
          onpointerup={onListPointerUp}
          onpointercancel={() => (tapStart = null)}
        >
          <!-- Rows show whenever there are any. Without them, the pane is loading
             until the room is answered for, and only then empty. -->
          {#if $messages.length === 0 && !$loaded}
            <div class="chat-placeholder">
              {#if $loadRefused}
                {@render refusedLoad()}
              {:else}
                <LoadingOctopus label="Loading messages…" />
              {/if}
            </div>
          {:else if $messages.length === 0}
            <div class="chat-placeholder">
              {#if $view === 'unread'}
                <Icon icon={CheckCheck} size="xl" />
                <p>All caught up</p>
              {:else if $view === 'starred'}
                <Icon icon={Star} size="xl" />
                <p>Nothing starred yet.</p>
                <span class="hint">Hover a message and hit the star.</span>
              {:else if $view === 'all'}
                <Icon icon={MessageSquare} size="xl" />
                <p>No messages yet</p>
              {:else if $offlineTranscript}
                <!-- An empty room offline is two different facts, and the prompt
                   to ask something is only right for one of them. Nothing is
                   saved for this room — it was never opened with a connection,
                   or its tail has expired — and saying so is the difference
                   between a room that is empty and a room that cannot be read
                   from here. The composer below still queues, which is why the
                   second line says so rather than leaving it to be found. -->
                <Icon icon={MessageSquare} size="xl" />
                <p>Nothing from this room is saved on this device.</p>
                <span class="hint">
                  Its messages are here again when you’re back online.{archivedOpen
                    ? ''
                    : ' You can still write one — it waits until then.'}
                </span>
              {:else if roomOff}
                {@render roomOffNotice(roomOff)}
              {:else if archivedOpen}
                <Icon icon={MessageSquare} size="xl" />
                <p>No messages yet</p>
              {:else}
                <Icon icon={MessageSquare} size="xl" />
                <p>
                  {activeRoom
                    ? `Ask anything in #${activeRoom.name.replace(/^#+/, '')}.`
                    : 'Ask Istota anything.'}
                </p>
                <span class="hint">Configuration help, quick tasks, or one-off questions.</span>
              {/if}
            </div>
          {:else}
            <!-- Older-history affordance (B3): a spinner while a page loads, a
				     quiet marker once the start of the conversation is reached. -->
            <div class="transcript" bind:this={transcriptEl}>
              {#if $loadRefused}
                <!-- Only messages waiting to be sent are on screen. -->
                <div class="chat-placeholder beside-rows">{@render refusedLoad()}</div>
              {:else if $loadingOlder}
                <div class="older-status" role="status">Loading older messages…</div>
              {:else if $loaded && !$hasMore && !$offlineTranscript}
                <div class="older-status begin">Beginning of conversation</div>
              {/if}
              {#each transcriptRows as message, i (message.cid)}
                {#if message.createdAt && startsNewDay(transcriptRows, i, placed.moved)}
                  <div class="day-divider" role="separator">
                    <span class="day-label">{dayLabel(message.createdAt)}</span>
                  </div>
                {/if}
                <Message
                  {message}
                  continuation={isContinuation(i)}
                  steerNotes={placed.read?.get(message.cid)}
                  {userName}
                  userId={userId ?? undefined}
                  {userAvatar}
                  {botName}
                  {botAvatar}
                  onConfirm={session.confirm}
                  onReject={session.reject}
                  onToggleStar={session.toggleStar}
                  onDelete={askDeleteMessage}
                  onRetry={inViewMode || archivedOpen ? undefined : retryFailedSend}
                  onRetryTask={inViewMode || archivedOpen || readOnlyPhone
                    ? undefined
                    : retryFailedTask}
                  retryBusy={busy}
                  onQueueSend={inViewMode || archivedOpen ? undefined : releaseQueuedSend}
                  onQueueEdit={inViewMode || archivedOpen ? undefined : editQueuedSend}
                  onQueueRemove={inViewMode ? undefined : session.removeQueued}
                  onReply={inViewMode || archivedOpen || readOnlyPhone || readOnlyThread
                    ? undefined
                    : stageReply}
                  onJumpToMessage={inViewMode ? undefined : jumpToCitedMessage}
                  onRoomClick={inViewMode ? openRoom : undefined}
                  onJump={(token, taskId) => {
                    if (get(rooms).some((room) => room.token === token)) {
                      pushChatJump({ kind: 'room', room: token, task: taskId });
                    } else {
                      // Keep the store's missing-room notice without adding an unreachable entry.
                      void session.jumpToTask(token, taskId);
                    }
                  }}
                  onOpenRoom={openRoom}
                  onDiscuss={inViewMode ? undefined : discussInPrivate}
                  onImageOpen={viewer.openImages}
                  drafts={draftsForRow(message)}
                  draftActions={inViewMode ? undefined : draftActions}
                  networkRequests={networkRequestsForRow(message)}
                  settledNetworkRequests={settledNetworkRequestsForRow(message)}
                  onNetworkRequestsChanged={inViewMode ? undefined : session.refreshNetworkRequests}
                  onNetworkRequestDecided={inViewMode
                    ? undefined
                    : session.recordNetworkRequestDecision}
                  externalDisplay={$externalTurnDisplay}
                  aggregate={inViewMode}
                  unreadMarks={inViewMode && $readOnView}
                  active={message.cid === activeCid}
                  touch={pointerIsTouch}
                  phoneGroup={!inViewMode && !!activeRoom && isWhatsAppGroup(activeRoom)}
                  mentions={mentionTargets}
                />
              {/each}
              {#if roomOff && !inViewMode}
                {@render roomOffNotice(roomOff)}
              {/if}
            </div>
          {/if}
          <!-- Bottom reserve: keeps the newest message clear of the docked
             composer. A spacer rather than padding on the scroller, because the
             fade below is a sticky child and sticky is constrained to its
             containing block's *content* box — as padding, the reserve would
             park the fade that far above the scrollport's bottom edge. Either
             way it is inside the scroller, so scrollHeight accounts for it and
             the stick-to-bottom pin stays a plain `scrollTop = scrollHeight`.

             Only with messages present: with none, there is nothing to keep
             clear of the pill, and the reserve made the scroller taller than
             its own viewport, so the bottom-pin scrolled the empty-state notice
             up by the reserve's height — it read as sitting above centre for
             exactly the composer's worth of space. Without it the empty
             scroller has no scroll range and `height: 100%` centres in the
             scrollport. -->
          {#if $messages.length > 0}
            <div class="composer-reserve" aria-hidden="true"></div>
          {/if}
          {#if !inViewMode && $messages.length > 0}
            <!-- Fade layer, sized to the composer band it sits behind: content
               scrolling into that band dissolves into the pane fill instead of
               running under the pill at full strength. It is a child of the
               scroller (sticky, pinned to the bottom of the scrollport) rather
               than an overlay over it, because a scroller paints its scrollbar
               above its own content — an overlay sibling painted over the
               bottom of the scrollbar too, so the thumb dissolved along with
               the text. -->
            <div class="composer-fade" aria-hidden="true"></div>
          {/if}
        </div>
        <!-- Jump-to-latest: shown only when scrolled up off the bottom. -->
        {#if showJumpToLatest}
          <button
            class="jump-latest"
            onclick={jumpToLatest}
            aria-label="Scroll to latest message"
            title="Scroll to latest"
          >
            <Icon icon={ChevronDown} size="lg" />
          </button>
        {/if}
      </div>
    {/if}
    {#if !inViewMode && !noRoom}
      <!-- Sending is room-scoped; aggregate views are read-only panes.
           Docked over the transcript rather than sharing the column with it, so
           the message list runs the full height of the pane and content passes
           under the composer instead of stopping short of it.

           It carries the composer and nothing else. The offline banner used to
           ride here too, which is what made the dock render in an aggregate
           view that has no composer at all; it is the shell's `extras` band
           now, so this condition is back to the one thing the dock is for. -->
      <div class="composer-dock" bind:this={dockEl}>
        {#if archivedOpen && activeRoom}
          <p class="readonly-notice with-action" role="note">
            This room is archived.
            <Button
              variant="secondary"
              size="sm"
              class="touch-target"
              onclick={() => void setArchived(activeRoom, false)}>Unarchive</Button
            >
          </p>
        {:else if readOnlyThread}
          <!-- The server's 409 says the same thing (`EMAIL_THREAD_READ_ONLY`). -->
          <p class="readonly-notice" role="note">
            This is an email thread. Ask from your private chat and the bot will draft the reply.
          </p>
        {:else if readOnlyPhone}
          <!-- A phone room is read-only here (decided 2026-10-01): the turn
               belongs on the phone, and a web send would answer in web while
               the thread it started in heard nothing. A group too (ISSUE-585):
               nothing from a web turn reaches the group. -->
          <p class="readonly-notice" role="note">
            {#if readOnlyGroup}
              This room is a {readOnlyPhone} group and is read-only here. Write in the group on
              {readOnlyPhone} to take part.
            {:else}
              This room is the transcript of {readOnlyPhone === 'email' ? 'an' : 'a'}
              {readOnlyPhone} conversation and is read-only here. Reply by
              {readOnlyPhone} to continue it.
            {/if}
          </p>
        {:else}
          <Composer
            onSend={(t, atts, reply) => {
              // Sending is the end of reading back: whatever the user had scrolled
              // up to look at, the message they just wrote — and the reply to it —
              // is what they want to see. So the send re-arms the stick-to-bottom
              // latch rather than respecting it, which is the one case where the
              // "only if you were already at the bottom" rule is wrong.
              //
              // Pinned immediately as well as latched: `send` is async, so the
              // message may be a network round trip away, and the transcript
              // should be waiting at the bottom for it rather than jumping when it
              // lands. The $messages effect covers the landing itself.
              atBottom = true;
              showJumpToLatest = false;
              // See retryFailedSend: the store settles its own failures onto the
              // message row, so this only covers a rejection that escaped it.
              // A cited row decides the link, so the thread rides only a send
              // that cites nothing; either way the chip is spent.
              const about = reply ? undefined : linkTarget?.about;
              linkTarget = null;
              session
                .send(t, atts, reply ?? undefined, about)
                .catch(() => notifyError('Couldn’t send that message.'));
              tick().then(() => pinToBottom());
            }}
            onCancel={() => session.cancel()}
            {busy}
            queueing={busy || !$online}
            {queueFull}
            placeholder="Your message…"
            {draftKey}
            incognitoRoomId={activeRoom?.incognito ? activeRoom.id : null}
            sendSettled={settleSignal}
            replyTo={stagedReply}
            onReplyChange={(msgId) => (stagedReplyId = msgId)}
            linkTarget={linkTarget ? { name: linkTarget.name } : null}
            onLinkClear={() => (linkTarget = null)}
            restoreSend={returnedSend}
            bind:holdsContent={composerHoldsContent}
            mentionCandidates={mentionTargets}
          />
        {/if}
      </div>
    {/if}
  </div>

  <NewIncognitoRoomDialog bind:open={creatingIncognito} onCreate={createIncognitoRoom} />

  {#if settingsRoom}
    <RoomSettings
      room={settingsRoom}
      onSave={saveRoomSettings}
      onDelete={deleteRoom}
      onPromote={promoteRoom}
      onClose={() => (settingsRoom = null)}
      userId={userId ?? undefined}
      onMembersChanged={membersChanged}
      onLeft={leftRoom}
      modelRefusal={settingsModelRefusal}
    />
  {/if}

  {#if memoryRoom}
    <RoomMemory
      open
      roomId={memoryRoom.id}
      roomName={memoryRoom.name}
      onClose={() => (memoryRoom = null)}
    />
  {/if}

  {#if notesRoom}
    <RoomMemory
      open
      kind="mine"
      roomId={notesRoom.id}
      roomName={notesRoom.name}
      onClose={() => (notesRoom = null)}
    />
  {/if}

  <ConfirmDialog
    bind:open={confirmMarkAllRead}
    title="Mark all rooms as read"
    message="Are you sure you want to mark all rooms as read? This can't be undone."
    confirmLabel="Mark all read"
    confirmVariant="primary"
    onConfirm={performMarkAllRead}
  />

  <ConfirmDialog
    bind:open={confirmDeleteMessage}
    title="Delete message"
    message={deleteReachesTalk
      ? "Are you sure you want to delete this message? It will be removed from this conversation and from the Nextcloud Talk room it's synced with. This can't be undone."
      : "Are you sure you want to delete this message? This can't be undone."}
    confirmLabel="Delete"
    onCancel={() => (pendingDeleteCid = null)}
    onConfirm={performDeleteMessage}
  />

  <!-- Rendered unconditionally: the component's own `{#if}` is inside it, and
       its gesture teardown assumes it is never unmounted between two opens. -->
</AppShell>

<style>
  /* The room's brain pin and model default beside the header title, Chip's
	   xs look; either opens the room-settings modal. */
  .room-badges {
    display: inline-flex;
    align-items: center;
    gap: var(--chip-gap);
  }

  /* The brain pin, in the interactive blue rather than the model badge's
	   muted gray — two overrides sitting side by side have to be tellable
	   apart at a glance, and they are set in the same modal, so shape is not
	   available to separate them. Blue rather than a status color on purpose:
	   a pinned brain is a choice someone made, not a severity. Read-only
	   where the user cannot change the pin: same colour, minus the
	   affordance. */
  .room-badges :global(.brain-badge) {
    color: var(--accent-blue);
    box-shadow: inset 0 0 0 1px var(--accent-blue);
  }

  .chat-pane {
    flex: 1;
    min-height: 0;
    display: flex;
    flex-direction: column;
    /* Anchors the docked composer. */
    position: relative;
    /* Published as a variable as well as applied: the docked composer paints
       this same fill behind itself and fades the transcript out into it, and it
       can't read a sibling component's `background`. */
    --chat-bg: var(--surface-reading);
    background: var(--chat-bg);
    /* Soften body text a step (scoped to chat) to ease sustained reading. The
		   token flips to a soft dark in light, so this needs no override. */
    --text-primary: var(--text-reading);
    /* :root resolves --hover-fg against its own --text-primary, so restate it
       here or a hovered control in the pane brightens past the softened text. */
    --hover-fg: var(--text-primary);
  }

  /* The composer floats over the transcript instead of taking a row of its own,
	   so the message list keeps the full pane height and content scrolls under it.
	   The composer itself is transparent — the fade layer below is the backdrop —
	   and the transcript reserves the dock's measured height as bottom padding. */
  .composer-dock {
    position: absolute;
    left: 0;
    right: 0;
    bottom: 0;
    z-index: 6;
  }
  .readonly-notice {
    margin: 0;
    padding: var(--space-3) var(--space-4) max(var(--space-3), var(--safe-bottom));
    text-align: center;
    font-size: var(--text-sm);
    color: var(--text-muted);
    background: var(--surface-base);
    border-top: 1px solid var(--border-default);
  }
  .readonly-notice.with-action {
    display: flex;
    align-items: center;
    justify-content: center;
    gap: var(--space-3);
    --touch-target-h: var(--touch-comfort);
  }

  /* Covers the composer's band plus a short run-up above it, so the dissolve is
	   already under way before content reaches the pill. The gradient's solid stop
	   is an absolute length rather than a percentage: the band's height moves with
	   the composer (attachments, wrapped text), and a percentage would stretch the
	   soft part with it — the fade would start over the transcript proper on a
	   tall composer. z-index keeps it under the jump-to-latest FAB (5) and the
	   dock (6); pointer-events: none so it never swallows a click. */
  .composer-fade {
    position: sticky;
    bottom: 0;
    height: calc(var(--composer-h, 0px) + 1.5rem);
    /* Cancels its own height so it overlaps the reserve above rather than
       extending the scroll range. */
    margin-top: calc(-1 * (var(--composer-h, 0px) + 1.5rem));
    background: linear-gradient(to bottom, transparent, var(--chat-bg) 2.5rem);
    pointer-events: none;
  }

  .composer-reserve {
    height: calc(var(--composer-h, 0px) + 1rem);
  }

  /* Wrapper anchors the floating jump-to-latest button to the bottom of the
	   scroll area; the button offsets itself above the docked composer. */
  .messages-wrap {
    position: relative;
    flex: 1;
    min-height: 0;
    display: flex;
    flex-direction: column;
  }
  .messages {
    flex: 1;
    min-height: 0;
    overflow-y: auto;
    /* The transcript owns the vertical gesture. Without this, a pan that runs
		   past the top or bottom of the list chains to the page, which on mobile
		   reads as the page bouncing while the messages sit still. */
    overscroll-behavior: contain;
    /* Row padding lives in Message (so the hover highlight spans the full
		   channel width, Discord-style). Just a little breathing room here. */
    /* The bottom reserve is the `.composer-reserve` spacer at the end of the
			 list rather than padding here — see its comment in the markup. */
    padding: var(--space-2) 0 0;
    width: 100%;
  }

  /* Jump-to-latest FAB — appears bottom-right when the user scrolls up off the
	   newest message; click smooth-scrolls back to the bottom. */
  .jump-latest {
    position: absolute;
    /* Centered over the scroll area. It used to hang off the right edge to line
		   up with the old square send button; against the composer's round send
		   circle that reads as two mismatched arrows stacked in the same corner,
		   so it sits in the middle instead — which also keeps it clear of the
		   text as the pill grows. The centering translate is folded into the
		   hover/active transforms below, or they would cancel it. */
    left: 50%;
    transform: translateX(-50%);
    /* Rides above the docked composer, which now overlaps this wrapper's bottom
			 edge; without the offset it would sit behind the pill. */
    bottom: calc(var(--composer-h, 0px) + 0.75rem);
    z-index: 5;
    display: flex;
    align-items: center;
    justify-content: center;
    width: 36px;
    height: 36px;
    border-radius: var(--radius-pill);
    border: 1px solid var(--border-default);
    background: var(--surface-overlay);
    color: var(--text-primary);
    box-shadow: var(--shadow-overlay);
    cursor: pointer;
    /* Fully opaque: centered it floats over message text rather than over the
		   right margin, and the old 0.9 let that text read straight through. */
    opacity: 1;
    transition: transform var(--transition-fast);
  }
  .jump-latest:hover {
    transform: translate(-50%, -1px);
  }
  .jump-latest:active {
    transform: translate(-50%, 0);
  }

  .chat-placeholder {
    height: 100%;
    /* The composer is docked *over* the scrollport, so centring in the full
		   height puts the notice half a composer below the middle of the space the
		   user can actually see. Reserving the pill's height discounts it from the
		   centring instead. Inside the 100% (border-box globally), so unlike the
		   `.composer-reserve` spacer this adds no scroll range for the
		   stick-to-bottom pin to act on — the reason the notice used to read high
		   by the same measure. 0 in an aggregate view, which has no dock. */
    padding-bottom: var(--composer-h, 0px);
    /* Message rows get their inset from Message; an empty state has no row, so
		   without this the notice runs edge to edge — most visibly the offline
		   one, whose two-line hint then touches both sides of a phone. */
    padding-inline: var(--space-6);
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    gap: var(--space-2);
    color: var(--text-dim);
    /* The loading state's octopus is sized in em off this. The empty states
	     set their own larger type on the `<p>` below. */
    font-size: var(--text-sm);
    text-align: center;
  }
  .chat-placeholder.beside-rows {
    height: auto;
    padding-block: var(--space-6);
  }
  .chat-placeholder p {
    margin: 0.2rem 0 0;
    color: var(--text-muted);
    font-size: var(--text-base);
  }
  .chat-placeholder .hint {
    font-size: var(--text-sm);
  }

  /* Older-history affordance (ISSUE-131): a centered, low-key status row at the
	   top of the transcript while a previous page loads or once the start is
	   reached. */
  .older-status {
    text-align: center;
    color: var(--text-dim);
    font-size: var(--text-sm);
    padding: var(--space-2) var(--space-3) var(--space-3);
  }
  .older-status.begin {
    color: var(--text-dim);
    opacity: 0.6;
  }

  /* Day divider (ISSUE-127): a centered date pill on a hairline rule, marking
	   the boundary between calendar days in the transcript. */
  .day-divider {
    display: flex;
    align-items: center;
    gap: var(--space-2);
    margin: var(--space-4) 0 var(--space-1);
    padding: 0 var(--space-3);
  }
  .day-divider::before,
  .day-divider::after {
    content: '';
    flex: 1;
    height: 1px;
    background: var(--border-subtle);
  }
  .day-label {
    flex-shrink: 0;
    font-size: var(--text-xs);
    font-weight: var(--weight-semibold);
    letter-spacing: 0.02em;
    color: var(--text-dim);
    text-transform: uppercase;
  }

  /* No horizontal padding: this sits inside .sidebar-list, which already
	   insets its children, so the button lines up with the rows around it. */
  .room-new {
    padding: 0 0 var(--space-2);
  }
  .room-add-row {
    display: flex;
    align-items: center;
    gap: var(--space-1);
  }
  .room-add {
    display: flex;
    align-items: center;
    gap: var(--space-2);
    width: 100%;
    background: none;
    border: 1px dashed var(--border-default);
    color: var(--text-muted);
    font: inherit;
    font-size: var(--text-sm);
    padding: var(--space-2) var(--space-2);
    border-radius: var(--radius-sm);
    cursor: pointer;
  }
  .room-add:hover {
    color: var(--text-primary);
    border-color: var(--text-dim);
  }
  /* A room with unseen bot/system messages reads bolder; the active room never
	   bolds (looking at it is reading it). */
  .room-name.unread {
    font-weight: var(--weight-bold);
    color: var(--text-primary);
  }
  .header-phone {
    display: inline-flex;
    flex-shrink: 0;
    color: var(--text-dim);
  }
  .header-shared {
    display: inline-flex;
    flex-shrink: 0;
    color: var(--accent-blue);
  }
  .header-group {
    display: inline-flex;
    min-width: 0;
    max-width: 10rem;
  }
  .header-group :global(.group-label) {
    min-width: 0;
  }

  .room-notice {
    padding: var(--space-2) var(--space-3) 0;
  }
  .room-notice p {
    margin: 0 0 var(--space-2);
  }
  .room-off-row {
    margin: var(--space-3) auto var(--space-2);
    max-width: 36rem;
    padding: var(--space-2) var(--space-3);
    border: 1px solid var(--border-default);
    border-radius: var(--radius-sm);
    color: var(--text-dim);
    font-size: var(--text-sm);
    text-align: center;
  }
  .room-off-title {
    display: inline-flex;
    align-items: center;
    gap: var(--space-1);
    color: var(--text-primary);
    font-weight: var(--weight-semibold);
  }
  .room-off-row p {
    margin: var(--space-1) 0 0;
  }

  /* Jump-to-response: a brief pulse on the row a search result jumps to. The
	   class is toggled on the Message component's root (data-cid anchor), so the
	   class is :global, held under the transcript list so it cannot leak; it
	   fades a soft accent wash under the row for ~2s. */
  .messages :global(.jump-highlight) {
    animation: jump-pulse 2s ease-out;
    border-radius: var(--radius-card);
  }
  @keyframes jump-pulse {
    0% {
      background: color-mix(in srgb, var(--accent-amber) 26%, transparent);
    }
    100% {
      background: transparent;
    }
  }
  @media (prefers-reduced-motion: reduce) {
    .messages :global(.jump-highlight) {
      animation-duration: 0.01ms;
    }
  }
</style>
