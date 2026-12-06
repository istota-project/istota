import { beforeEach, afterEach, expect, it, vi } from 'vitest';
import { render, cleanup, screen, fireEvent, waitFor, within } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import type { User, UserProfile, PushDevice } from '$lib/api';

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);

import Preferences from './preferences/+page.svelte';
import Notifications from './notifications/+page.svelte';
import { page } from '$app/state';
import { base } from '$app/paths';
import SettingsLayout from './+layout.svelte';
import Harness from '$lib/currentUserHarness.test.svelte';
import { startNotificationPoll, resetNotifications } from '$lib/stores/notifications';

const person = {
  username: 'alice',
  display_name: 'Alice',
  bot_name: 'Istota',
  is_admin: false,
  features: {
    chat: true,
    feeds: false,
    location: false,
    money: false,
    health: false,
    briefings: false,
    google_workspace: false,
    google_workspace_enabled: false,
    admin: false,
  },
} satisfies User;
let profile: UserProfile;
const device: PushDevice = {
  id: 7,
  platform: 'ios',
  app_version: '0.11.0',
  environment: 'sandbox',
  token_tail: 'ababab',
  created_at: '2026-01-01T00:00:00Z',
  last_seen_at: null,
  last_error: null,
  content: 'legacy',
  stale_key: false,
  enrollment_state: 'active',
};

beforeEach(() => {
  vi.clearAllMocks();
  page.url = new URL(`http://localhost${base}/settings/notifications`) as typeof page.url;
  Object.defineProperty(navigator, 'userAgent', { value: 'Mozilla/5.0', configurable: true });
  profile = {
    user_id: 'alice',
    display_name: 'Alice',
    email_addresses: [],
    timezone: 'UTC',
    log_channel: '',
    alerts_channel: '',
    max_foreground_workers: 0,
    max_background_workers: 0,
    disabled_skills: [],
    trusted_email_senders: [],
    quiet_email_senders: [],
    disabled_modules: [],
    default_destination: 'talk',
    default_room: '',
    routing: {},
    external_turn_display: 'collapsed',
    relay_delivery: '',
    briefing_email_html: true,
    timezone_follow_location: false,
    show_nav_unread_badges: false,
    push_chat_alerts: 'alerts',
    push_preview: true,
  };
  api.getProfile.mockImplementation(async () => ({ profile: structuredClone(profile) }));
  api.getModules.mockResolvedValue({ modules: [] });
  api.listPushCategories.mockResolvedValue({
    categories: [
      { id: 'confirmation', label: 'Approvals' },
      { id: 'new_source', label: 'A new source from the server' },
    ],
  });
  api.listPushDevices.mockResolvedValue({ devices: [] });
  api.deletePushDevice.mockResolvedValue({ ok: true });
  api.updateProfile.mockImplementation(async (patch) => {
    Object.assign(profile, JSON.parse(JSON.stringify(patch)));
    return {};
  });
});
afterEach(() => {
  cleanup();
  localStorage.clear();
  resetNotifications();
  vi.unstubAllGlobals();
});

function mount() {
  return render(Harness, { user: person, component: Notifications, layout: SettingsLayout });
}

it('links to a dedicated Notifications section', async () => {
  mount();
  expect(await screen.findByRole('link', { name: 'Notifications' })).toHaveAttribute(
    'href',
    `${base}/settings/notifications`,
  );
});

it.each(['Mozilla/5.0', 'Mozilla/5.0 IstotaApp/0.10.0'])(
  'renders preferences and the device stand-in for %s',
  async (userAgent) => {
    Object.defineProperty(navigator, 'userAgent', { value: userAgent, configurable: true });
    mount();
    expect(
      await screen.findByText(/Every iPhone and iPad signed in to the Istota app/),
    ).toBeInTheDocument();
    expect(await screen.findByText('No devices registered.')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Register/ })).toBeNull();
    expect(screen.getByRole('button', { name: /^Chat notifications(?: |$)/ })).toBeEnabled();
    expect(await screen.findByRole('checkbox', { name: 'Approvals' })).toBeEnabled();
  },
);

it('saves categories and both preferences through the shared settings Save action', async () => {
  api.getNotificationCounts.mockResolvedValue({ open: 4, actionable: 1, push_badge: 2 });
  startNotificationPoll();
  mount();
  const previews = await screen.findByRole('checkbox', { name: /Show message previews/ });
  expect(previews).toBeChecked();
  await fireEvent.click(previews);
  await fireEvent.click(await screen.findByRole('checkbox', { name: 'Approvals' }));
  await fireEvent.pointerDown(screen.getByRole('button', { name: /^Chat notifications(?: |$)/ }), {
    pointerType: 'mouse',
    button: 0,
  });
  const option = await screen.findByRole('option', { name: 'Badge only' });
  await fireEvent.pointerUp(option, { pointerType: 'mouse', button: 0 });
  await fireEvent.click(option);
  expect(api.updateProfile).not.toHaveBeenCalled();
  await fireEvent.click(screen.getByRole('button', { name: 'Save changes' }));
  await waitFor(() =>
    expect(api.updateProfile).toHaveBeenCalledWith({
      push_chat_alerts: 'badge',
      push_preview: false,
      push_inbox_categories: { confirmation: false },
    }),
  );
  await waitFor(() =>
    expect(screen.getByRole('button', { name: /^Chat notifications(?: |$)/ })).toHaveTextContent(
      'Badge only',
    ),
  );
  expect(screen.getByRole('checkbox', { name: /Show message previews/ })).not.toBeChecked();
  expect(api.getNotificationCounts).toHaveBeenCalledTimes(2);
});

it('removes a listed device immediately through its own API', async () => {
  api.listPushDevices.mockResolvedValue({ devices: [device] });
  mount();
  await fireEvent.click(await screen.findByRole('button', { name: 'Remove device ending ababab' }));
  expect(await screen.findByText('No devices registered.')).toBeInTheDocument();
  expect(api.deletePushDevice).toHaveBeenCalledWith(7);
  expect(api.updateProfile).not.toHaveBeenCalled();
});

it('keeps the row and reports a failed removal', async () => {
  api.listPushDevices.mockResolvedValue({ devices: [device] });
  api.deletePushDevice.mockRejectedValueOnce(new Error('Removal failed'));
  mount();
  await fireEvent.click(await screen.findByRole('button', { name: 'Remove device ending ababab' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('Removal failed');
  expect(screen.getByRole('button', { name: 'Remove device ending ababab' })).toBeEnabled();
});

it('uses server labels and enables missing category keys without dirtying the profile', async () => {
  const realApi = await vi.importActual<typeof import('$lib/api')>('$lib/api');
  const fetch = vi.fn(async () =>
    Response.json({
      categories: [
        { id: 'confirmation', label: 'Approvals' },
        { id: 'new_source', label: 'A new source from the server' },
      ],
    }),
  );
  vi.stubGlobal('fetch', fetch);
  api.listPushCategories.mockImplementationOnce(realApi.listPushCategories);
  profile.push_inbox_categories = { confirmation: false };
  mount();
  expect(await screen.findByRole('checkbox', { name: 'Approvals' })).not.toBeChecked();
  expect(screen.getByRole('checkbox', { name: 'A new source from the server' })).toBeChecked();
  expect(screen.getByRole('button', { name: 'Save changes' })).toBeDisabled();
  expect(api.getProfile).toHaveBeenCalledTimes(1);
  expect(fetch).toHaveBeenCalledWith(`${base}/api/push/categories`, expect.any(Object));
});

it('keeps edits across sections and saves them together', async () => {
  const view = mount();
  await fireEvent.click(await screen.findByRole('checkbox', { name: 'Approvals' }));
  expect(screen.getByRole('link', { name: 'Notifications' })).toHaveAttribute(
    'aria-current',
    'page',
  );
  page.url = new URL(`http://localhost${base}/settings/preferences`) as typeof page.url;
  await view.rerender({ user: person, component: Preferences, layout: SettingsLayout });
  await fireEvent.click(
    await screen.findByRole('checkbox', { name: /Show unread counts in navigation/ }),
  );
  expect(screen.queryByRole('heading', { name: 'Push notifications' })).toBeNull();
  page.url = new URL(`http://localhost${base}/settings/notifications`) as typeof page.url;
  await view.rerender({ user: person, component: Notifications, layout: SettingsLayout });
  expect(await screen.findByRole('checkbox', { name: 'Approvals' })).not.toBeChecked();
  expect(api.getProfile).toHaveBeenCalledTimes(1);
  await fireEvent.click(screen.getByRole('button', { name: 'Save changes' }));
  await waitFor(() =>
    expect(api.updateProfile).toHaveBeenCalledExactlyOnceWith({
      show_nav_unread_badges: true,
      push_inbox_categories: { confirmation: false },
    }),
  );
  await waitFor(() => expect(screen.getByRole('button', { name: 'Save changes' })).toBeDisabled());
});

it('can re-enable a stored disabled category', async () => {
  profile.push_inbox_categories = { confirmation: false };
  mount();
  await fireEvent.click(await screen.findByRole('checkbox', { name: 'Approvals' }));
  await fireEvent.click(screen.getByRole('button', { name: 'Save changes' }));
  await waitFor(() =>
    expect(api.updateProfile).toHaveBeenCalledExactlyOnceWith({
      push_inbox_categories: { confirmation: true },
    }),
  );
  await waitFor(() => expect(screen.getByRole('button', { name: 'Save changes' })).toBeDisabled());
  expect(screen.getByRole('checkbox', { name: 'Approvals' })).toBeChecked();
});

it('keeps category edits after a failed save so they can be retried', async () => {
  api.updateProfile.mockRejectedValueOnce(new Error('Save refused'));
  mount();
  await fireEvent.click(await screen.findByRole('checkbox', { name: 'Approvals' }));
  await fireEvent.click(screen.getByRole('button', { name: 'Save changes' }));
  expect(await screen.findByText('Save refused')).toBeInTheDocument();
  expect(screen.getByRole('checkbox', { name: 'Approvals' })).not.toBeChecked();
  expect(screen.getByRole('button', { name: 'Save changes' })).toBeEnabled();
  await fireEvent.click(screen.getByRole('button', { name: 'Save changes' }));
  await waitFor(() => expect(screen.getByRole('button', { name: 'Save changes' })).toBeDisabled());
  expect(profile.push_inbox_categories).toEqual({ confirmation: false });
});

it('reports category loading failure while leaving devices and preferences usable', async () => {
  api.listPushCategories.mockRejectedValueOnce(new Error('Categories unavailable'));
  mount();
  expect(await screen.findByRole('alert')).toHaveTextContent('Categories unavailable');
  expect(await screen.findByText('No devices registered.')).toBeInTheDocument();
  expect(screen.getByRole('checkbox', { name: /Show message previews/ })).toBeEnabled();
  await fireEvent.click(screen.getByRole('button', { name: 'Retry categories' }));
  expect(await screen.findByRole('checkbox', { name: 'Approvals' })).toBeChecked();
  expect(screen.queryByRole('alert')).toBeNull();
});

it('respects managed category and chat preferences', async () => {
  profile.managed = ['push_inbox_categories', 'push_chat_alerts', 'push_preview'];
  mount();
  expect(await screen.findByRole('checkbox', { name: /Approvals/ })).toBeDisabled();
  expect(screen.getByRole('checkbox', { name: /A new source from the server/ })).toBeDisabled();
  expect(screen.getByRole('button', { name: /^Chat notifications(?: |$)/ })).toBeDisabled();
  expect(screen.getByRole('checkbox', { name: /Show message previews/ })).toBeDisabled();
});

const binding = '0f8e4b0c-2a6d-4c4e-9a43-6d2f1b8e7c51';
function nativeShell(permission = 'granted', version = '0.12.0') {
  Object.defineProperty(navigator, 'userAgent', {
    value: `IstotaApp/${version}`,
    configurable: true,
  });
  const plugin = {
    permissions: vi.fn(async () => ({ permission, registered: false })),
    register: vi.fn(async () => ({
      permission: 'granted',
      token: 'ab'.repeat(32),
      environment: 'sandbox',
    })),
    setBadge: vi.fn(async () => {}),
  };
  const connection = {
    current: vi.fn(async () => ({
      connectionBinding: binding,
      generation: 3,
      baseURL: 'https://your-host.tld/istota/',
      state: 'active',
    })),
    recordPushRegistration: vi.fn(async () => {}),
  };
  const openAppSettings = vi.fn(async () => {});
  vi.stubGlobal('Capacitor', {
    Plugins: {
      IstotaPush: plugin,
      IstotaConnection: connection,
      IstotaLocation: { openAppSettings },
    },
  });
  api.getMobilePushCapabilities.mockResolvedValue({ delivery: 'direct' });
  // The server's list, which a registration adds this device to.
  let rows: PushDevice[] = [];
  api.listPushDevices.mockImplementation(async () => ({ devices: rows }));
  api.registerPushDevice.mockImplementation(async (body) => {
    rows = [{ ...device, id: 41, token_tail: 'ababab', app_version: body.app_version }];
    return { id: 41 };
  });
  return { plugin, connection, openAppSettings };
}

it('registers this device on its own, bound to the app connection, with no button', async () => {
  const { plugin, connection } = nativeShell('prompt');
  mount();
  expect(await screen.findByText('This iPhone · iOS 0.12.0 · …ababab')).toBeInTheDocument();
  expect(plugin.register).toHaveBeenCalledOnce();
  expect(api.registerPushDevice).toHaveBeenCalledWith({
    token: 'ab'.repeat(32),
    environment: 'sandbox',
    platform: 'ios',
    app_version: '0.12.0',
    connection_binding: binding,
    connection_generation: 3,
  });
  expect(connection.recordPushRegistration).toHaveBeenCalledWith({
    registrationId: 41,
    connectionBinding: binding,
    generation: 3,
  });
  expect(screen.queryByRole('button', { name: /Register|Remove/ })).toBeNull();
  expect(screen.getByText(/To stop notifications on this iPhone/)).toBeInTheDocument();
});

it('registers through the real cookie-authenticated API client', async () => {
  nativeShell();
  const real = await vi.importActual<typeof import('$lib/api')>('$lib/api');
  api.registerPushDevice.mockImplementation(real.registerPushDevice);
  const request = vi.fn(async () => new Response(JSON.stringify({ id: 7 })));
  vi.stubGlobal('fetch', request);
  mount();
  await waitFor(() => expect(request).toHaveBeenCalledTimes(1));
  const [url, options] = request.mock.calls[0] as unknown as [string, RequestInit];
  expect(url).toBe(`${base}/api/push/devices`);
  expect(options.method).toBe('POST');
  expect(options.credentials).toBe('same-origin');
});

it('leaves a current registration this connection made alone', async () => {
  nativeShell();
  localStorage.setItem('push.receipt', JSON.stringify({ binding, generation: 3, deviceId: 7 }));
  api.listPushDevices.mockResolvedValue({
    devices: [{ ...device, app_version: '0.12.0', token_tail: 'ababab' }],
  });
  mount();
  expect(await screen.findByText('This iPhone · iOS 0.12.0 · …ababab')).toBeInTheDocument();
  expect(api.registerPushDevice).not.toHaveBeenCalled();
});

it('points to iOS Settings when notifications are off for the app', async () => {
  const { plugin, openAppSettings } = nativeShell('denied');
  mount();
  expect(await screen.findByText(/Notifications are off for Istota/)).toBeInTheDocument();
  expect(plugin.register).not.toHaveBeenCalled();
  expect(api.registerPushDevice).not.toHaveBeenCalled();
  await fireEvent.click(screen.getByRole('button', { name: 'Open iOS Settings' }));
  expect(openAppSettings).toHaveBeenCalledTimes(1);
});

it('reports a failed registration and registers on Try again', async () => {
  nativeShell();
  api.registerPushDevice.mockRejectedValueOnce(new Error('Enrollment failed.'));
  mount();
  expect(await screen.findByRole('alert')).toHaveTextContent('Enrollment failed.');
  await fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
  expect(await screen.findByText('This iPhone · iOS 0.12.0 · …ababab')).toBeInTheDocument();
  expect(screen.queryByRole('alert')).toBeNull();
});

it('does not prompt or enroll when the page no longer owns the connection', async () => {
  const { plugin, connection } = nativeShell('prompt');
  connection.current.mockRejectedValueOnce(new Error('The connection changed.'));
  mount();
  expect(await screen.findByRole('alert')).toHaveTextContent('The connection changed.');
  expect(plugin.register).not.toHaveBeenCalled();
  expect(api.registerPushDevice).not.toHaveBeenCalled();
});

it('never asks on a server that sends no notifications', async () => {
  const { plugin } = nativeShell('prompt');
  api.getMobilePushCapabilities.mockResolvedValue({ delivery: 'unavailable' });
  mount();
  expect(
    await screen.findByText('This server is not set up to send notifications.'),
  ).toBeInTheDocument();
  expect(plugin.register).not.toHaveBeenCalled();
});

it('asks an app too old to register to be updated', async () => {
  const { plugin } = nativeShell('granted', '0.11.0');
  mount();
  expect(
    await screen.findByText('Update the Istota app to get notifications on this iPhone.'),
  ).toBeInTheDocument();
  expect(plugin.register).not.toHaveBeenCalled();
});

function rowFor(tail: string) {
  return within(screen.getByText(new RegExp(`…${tail}$`)).closest('li') as HTMLElement);
}

it('names each device’s content mode and says where private previews are opened', async () => {
  api.listPushDevices.mockResolvedValue({
    devices: [
      { ...device, id: 1, token_tail: '000001', content: 'encrypted' },
      { ...device, id: 2, token_tail: '000002', content: 'generic' },
      { ...device, id: 3, token_tail: '000003', content: 'legacy' },
    ],
  });
  mount();
  await screen.findByText(/…000001$/);
  rowFor('000001').getByText('Private previews');
  rowFor('000002').getByText('Private, no preview');
  rowFor('000003').getByText('Standard previews');
  expect(screen.getByText(/decrypted on the phone/)).toBeInTheDocument();
  expect(screen.queryByText(/restores private previews/)).toBeNull();
});

it('says opening the app restores private previews after a sender key change', async () => {
  api.listPushDevices.mockResolvedValue({
    devices: [{ ...device, content: 'generic', stale_key: true }],
  });
  mount();
  await screen.findByText(/…ababab$/);
  rowFor('ababab').getByText('Private, no preview');
  rowFor('ababab').getByText(/restores private previews/);
  expect(screen.queryByText(/Standard previews send message text/)).toBeNull();
});

it('leaves out the private explanation when every device is standard', async () => {
  api.listPushDevices.mockResolvedValue({ devices: [device] });
  mount();
  await screen.findByText(/…ababab$/);
  rowFor('ababab').getByText('Standard previews');
  expect(screen.queryByText(/decrypted on the phone/)).toBeNull();
  expect(screen.getByText(/Standard previews send message text/)).toBeInTheDocument();
});

it('enrolls a 0.15.0 app privately when the server offers it', async () => {
  const { plugin, connection } = nativeShell('granted', '0.15.0');
  const native = plugin as unknown as Record<string, ReturnType<typeof vi.fn>>;
  native.preparePrivateRegistration = vi.fn(async () => ({
    content: 'generic',
    generation: 'G'.repeat(22),
    token: 'cd'.repeat(32),
    environment: 'production',
    versions: [1],
  }));
  native.commitPrivateRegistration = vi.fn(async () => ({}));
  native.cancelPrivateRegistration = vi.fn(async () => ({}));
  api.getMobilePushCapabilities.mockResolvedValue({
    delivery: 'direct',
    private: { versions: [1] },
  });
  api.getPushSenderKey.mockResolvedValue({ version: 1, key_id: 'S'.repeat(43), public_key: 'P' });
  mount();
  await waitFor(() => expect(connection.recordPushRegistration).toHaveBeenCalledOnce());
  expect(api.registerPushDevice).toHaveBeenCalledWith({
    token: 'cd'.repeat(32),
    environment: 'production',
    platform: 'ios',
    app_version: '0.15.0',
    connection_binding: binding,
    connection_generation: 3,
    private: { version: 1, content: 'generic', generation: 'G'.repeat(22) },
  });
  expect(native.commitPrivateRegistration).toHaveBeenCalledWith({
    binding,
    generation: 'G'.repeat(22),
    deviceId: 41,
  });
  expect(native.cancelPrivateRegistration).not.toHaveBeenCalled();
});

it('keeps a lasting line on a device whose relay route needs repair', async () => {
  api.listPushDevices.mockResolvedValue({
    devices: [
      { ...device, id: 1, token_tail: '000001', content: 'encrypted', enrollment_state: 'repair' },
      { ...device, id: 2, token_tail: '000002', content: 'encrypted' },
    ],
  });
  mount();
  await screen.findByText(/…000001$/);
  expect(
    rowFor('000001').getByText(/Notifications to this device have stopped/),
  ).toBeInTheDocument();
  expect(rowFor('000001').getByText(/turns them\s+back on/)).toBeInTheDocument();
  expect(rowFor('000002').queryByText(/have stopped/)).toBeNull();
});

it('shows a stale key under relay delivery as a stopped device, not a preview change', async () => {
  // The server lists a stale relay enrollment as repair: nothing reaches it until it enrolls again.
  api.listPushDevices.mockResolvedValue({
    devices: [{ ...device, content: 'generic', stale_key: true, enrollment_state: 'repair' }],
  });
  mount();
  await screen.findByText(/…ababab$/);
  rowFor('ababab').getByText(/Notifications to this device have stopped/);
  expect(rowFor('ababab').queryByText(/restores private previews/)).toBeNull();
});

it('says a relay installation needs iOS 17 when this device cannot enroll privately', async () => {
  const { plugin } = nativeShell('granted', '0.16.0');
  const native = plugin as unknown as Record<string, ReturnType<typeof vi.fn>>;
  native.preparePrivateRegistration = vi.fn(async () => ({
    content: 'generic',
    generation: 'G'.repeat(22),
    token: 'cd'.repeat(32),
    environment: 'production',
    versions: [1],
  }));
  native.commitPrivateRegistration = vi.fn(async () => ({}));
  native.cancelPrivateRegistration = vi.fn(async () => ({}));
  api.getMobilePushCapabilities.mockResolvedValue({
    delivery: 'unavailable',
    private: { versions: [1] },
    relay: { versions: [1], url: 'https://relay.example.com/istota' },
  });
  api.getPushSenderKey.mockResolvedValue({ version: 1, key_id: 'S'.repeat(43), public_key: 'P' });
  api.registerPushDevice.mockRejectedValueOnce(
    Object.assign(new Error('private push not offered'), { status: 409 }),
  );
  mount();
  expect(await screen.findByRole('alert')).toHaveTextContent(
    'Private notifications on this server need iOS 17 or later.',
  );
  expect(native.cancelPrivateRegistration).toHaveBeenCalledOnce();
});

it('does not claim success when the app refuses the registration receipt', async () => {
  const { connection } = nativeShell();
  connection.recordPushRegistration.mockRejectedValueOnce(new Error('The connection changed.'));
  mount();
  expect(await screen.findByRole('alert')).toHaveTextContent('The connection changed.');
  expect(screen.queryByText(/This iPhone ·/)).not.toBeInTheDocument();
});
