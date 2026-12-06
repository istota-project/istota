import { shellAtLeast } from './native';

export type PushPermission = 'granted' | 'denied' | 'prompt';
export interface PushRegistration {
  permission: PushPermission;
  token: string | null;
  environment: 'production' | 'sandbox';
}
export interface PushOpen {
  kind: 'chat' | 'notification' | 'inbox';
  room_token?: string;
  room_id?: number;
  link?: string;
  notification_id?: number;
}
/** What the app's prepare returns; `generic` on iOS 15 and 16, which have no HPKE. */
export interface PreparedPrivateRegistration {
  content: 'encrypted' | 'generic';
  encryptionPublicKey?: string;
  encryptionKeyId?: string;
  generation: string;
  token: string;
  environment: 'production' | 'sandbox';
  versions: number[];
  /** From 0.17.0: the envelope version the new key is for. Absent from older apps, meaning 1. */
  version?: unknown;
  /** From 0.16.0, on a relay installation: the route the app enrolled, for the server only. */
  relay?: {
    route_id?: unknown;
    send_capability?: unknown;
    lease_expires_at?: unknown;
    /** The envelope version the app enrolled the route for, when it reports it. */
    envelope_version?: unknown;
  };
}
interface PrivatePushMethods {
  preparePrivateRegistration(input: {
    binding: string;
    senderKey: string;
    senderKeyId: string;
    versions?: number[];
  }): Promise<PreparedPrivateRegistration>;
  commitPrivateRegistration(input: {
    binding: string;
    generation: string;
    deviceId: number;
  }): Promise<object>;
  cancelPrivateRegistration(input: { binding: string; generation: string }): Promise<object>;
}
interface PushPlugin extends Partial<PrivatePushMethods> {
  permissions(): Promise<{ permission: PushPermission; registered: boolean }>;
  register(): Promise<PushRegistration>;
  setBadge(options: { count: number }): Promise<void>;
  consumePendingOpen(): Promise<{ open: PushOpen | null }>;
}
function pushPlugin(): PushPlugin | null {
  if (!shellAtLeast('0.11.0') || typeof window === 'undefined') return null;
  return (
    (window as { Capacitor?: { Plugins?: { IstotaPush?: PushPlugin } } }).Capacitor?.Plugins
      ?.IstotaPush ?? null
  );
}
export function pushAvailable(): boolean {
  return pushPlugin() !== null;
}

function privatePushPlugin(): PrivatePushMethods | null {
  if (!shellAtLeast('0.15.0')) return null;
  const plugin = pushPlugin();
  if (
    typeof plugin?.preparePrivateRegistration !== 'function' ||
    typeof plugin.commitPrivateRegistration !== 'function' ||
    typeof plugin.cancelPrivateRegistration !== 'function'
  ) {
    return null;
  }
  return plugin as PrivatePushMethods;
}
/** Whether this app can enroll for private push; the server's offer is a separate check. */
export function privatePushAvailable(): boolean {
  return privatePushPlugin() !== null;
}
/** Whether this app's prepare enrolls with a relay when the server delivers through one. */
export function relayPushAvailable(): boolean {
  return shellAtLeast('0.16.0') && privatePushPlugin() !== null;
}
export async function preparePrivateRegistration(input: {
  binding: string;
  senderKey: string;
  senderKeyId: string;
  /** The envelope versions discovery offers; an app before 0.17.0 ignores it. */
  versions?: number[];
}): Promise<PreparedPrivateRegistration | null> {
  return (await privatePushPlugin()?.preparePrivateRegistration(input)) ?? null;
}
export async function commitPrivateRegistration(input: {
  binding: string;
  generation: string;
  deviceId: number;
}): Promise<void> {
  await privatePushPlugin()?.commitPrivateRegistration(input);
}
export async function cancelPrivateRegistration(input: {
  binding: string;
  generation: string;
}): Promise<void> {
  await privatePushPlugin()?.cancelPrivateRegistration(input);
}
export async function pushPermissions(): Promise<{
  permission: PushPermission;
  registered: boolean;
} | null> {
  return (await pushPlugin()?.permissions()) ?? null;
}
export async function registerForPush(): Promise<PushRegistration | null> {
  return (await pushPlugin()?.register()) ?? null;
}
export async function setBadge(count: number): Promise<void> {
  await pushPlugin()?.setBadge({ count });
}
export async function consumePendingOpen(): Promise<PushOpen | null> {
  return (await pushPlugin()?.consumePendingOpen())?.open ?? null;
}
export function onPushOpen(handler: () => void): () => void {
  if (!pushAvailable()) return () => {};
  // The native buffer owns the payload; events only wake its consumer.
  const listener = () => handler();
  window.addEventListener('istotaPushOpen', listener);
  return () => window.removeEventListener('istotaPushOpen', listener);
}
