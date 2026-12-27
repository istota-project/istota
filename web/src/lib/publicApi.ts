/**
 * The signed-out pages' JSON calls: the web half of `webui/public_api.py`.
 *
 * Every call goes to `${base}/public/api/…`, outside `/api/`, and never through
 * `apiFetch`, since there is no session to lose: a 401 here would mean nothing.
 * Every answer is `{state, …}`, a fixed code the page words itself; nothing
 * the server says is shown as text. A GET hands out `csrf`, which the page's
 * POST sends back in `X-CSRF-Token`, with the session cookie the same GET set.
 *
 * Nothing throws. A request that never reached the server is `unreachable`
 * with status 0; an answer that is not the shape is `error`.
 */
import { base } from '$app/paths';
import type { DraftUrl, OutboundDraft } from '$lib/api';
import type { Strings } from '$lib/i18n/strings';

/** What every signed-out answer carries beside its own fields. */
export interface PublicAnswer {
  state: string;
  /** The HTTP status, or 0 when the request never got an answer. */
  status: number;
  bot_name?: string;
  /** A GET's: the bot icon as a `data:` URI, or null for the sigil. */
  mark?: string | null;
  /** A GET's: what the page's POST sends back. */
  csrf?: string;
  /**
   * A secret link's answers: the link user's language when the answer knows
   * the user and the page is translated; with no user known, the language the
   * link's address hinted at when the server lists it; else `en`.
   */
  lang?: string;
  /** With `lang`: the page's templates by registry id, for `$lib/i18n/strings`. */
  strings?: Strings;
}

async function call<T extends object>(path: string, init: RequestInit): Promise<PublicAnswer & T> {
  let resp: Response;
  try {
    resp = await fetch(`${base}/public/api${path}`, {
      ...init,
      credentials: 'same-origin',
      cache: 'no-store',
      referrerPolicy: 'no-referrer',
    });
  } catch {
    return { state: 'unreachable', status: 0 } as PublicAnswer & T;
  }
  let payload: unknown = null;
  try {
    payload = await resp.json();
  } catch {
    payload = null;
  }
  if (
    !payload ||
    typeof payload !== 'object' ||
    typeof (payload as PublicAnswer).state !== 'string'
  ) {
    return { state: 'error', status: resp.status } as PublicAnswer & T;
  }
  return { ...(payload as T), status: resp.status } as PublicAnswer & T;
}

/** A signed-out GET; `params` go in the query, which nginx keeps out of its log. */
export function publicGet<T extends object>(
  path: string,
  params: Record<string, string>,
): Promise<PublicAnswer & T> {
  return call<T>(`${path}?${new URLSearchParams(params)}`, { method: 'GET' });
}

/** A signed-out POST of a JSON body, with the CSRF token the page's GET handed out. */
export function publicPost<T extends object>(
  path: string,
  body: Record<string, string>,
  csrf: string,
): Promise<PublicAnswer & T> {
  return call<T>(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf },
    body: JSON.stringify(body),
  });
}

/**
 * `redirect` as an address the page may navigate to, or null for anything but
 * a web address (a `javascript:` one). The server alone chooses where a page
 * goes; this only refuses to go anywhere a link could not.
 */
export function webAddress(redirect: string | undefined): string | null {
  if (!redirect) return null;
  try {
    const address = new URL(redirect, window.location.href);
    return address.protocol === 'https:' || address.protocol === 'http:' ? address.href : null;
  } catch {
    return null;
  }
}

// ---- The context -------------------------------------------------------------

/** A sign-in method `[web] auth` may enable. */
export type SignInMethod = 'nextcloud' | 'email' | 'local_code';

/**
 * What the server knows that the page cannot: the enabled sign-in `methods`,
 * and `sheet`, whether the page is in the iOS app's sign-in sheet, which a
 * page has no way to detect. `next` is the landing key the server recorded,
 * for `signInAddress` and the Nextcloud link. A sign-in page's context adds
 * its CSRF tokens: `csrf` for its form, and on the sign-in page `code_csrf`
 * for the code request.
 */
export interface PublicContext {
  methods?: SignInMethod[];
  sheet?: boolean;
  code_csrf?: string;
  next?: string | null;
}

/** The pages whose context hands out CSRF tokens. */
export type SignInPage =
  'login' | 'sign-in-code' | 'reset' | 'set-password' | 'local' | 'mobile-approve';

/** A page the context knows by name: the sign-in pages, and the iOS app's last page, always in its sheet. */
export type ContextPage = SignInPage | 'mobile-complete';

/** What a page heads with: `ok` with the bot's name and mark, and the context above. */
export function getPublicContext(page?: ContextPage): Promise<PublicAnswer & PublicContext> {
  const query = page ? `?${new URLSearchParams({ page })}` : '';
  return call<PublicContext>(`/context${query}`, { method: 'GET' });
}

/** The sign-in page's address, keeping the landing key: without one it forgets where to go on. */
export function signInAddress(next: string | null | undefined): string {
  return `${base}/login${next ? `?next=${encodeURIComponent(next)}` : ''}`;
}

// ---- Signing in ----------------------------------------------------------------

/**
 * A sign-in's answer: `redirect` with the server's landing, which the page
 * navigates to, or a fixed state. The password form's every refusal is
 * `failed`, and its `code_required` means a code was mailed to finish with; the code request's are `invalid_email`, `throttled` and
 * `unavailable`; a code's are `bad` (try again) and `dead` (ask again).
 * `method_off` when email sign-in is off, and the convention's own states.
 */
export interface SignInResult {
  redirect?: string;
}

export function signInWithPassword(
  email: string,
  password: string,
  csrf: string,
): Promise<PublicAnswer & SignInResult> {
  return publicPost<SignInResult>('/sign-in', { email, password }, csrf);
}

/** `sent` whether or not the address can sign in; the page then asks for the code. */
export function requestSignInCode(email: string, csrf: string): Promise<PublicAnswer> {
  return publicPost<object>('/sign-in-code/request', { email }, csrf);
}

export function enterSignInCode(code: string, csrf: string): Promise<PublicAnswer & SignInResult> {
  return publicPost<SignInResult>('/sign-in-code', { code }, csrf);
}

/**
 * The Mac app's one-use login code, from its page's fragment: `redirect`, or
 * `dead` for every code that cannot sign in, `unavailable`, `method_off` and
 * the convention's own states.
 */
export function signInWithLocalCode(
  code: string,
  csrf: string,
): Promise<PublicAnswer & SignInResult> {
  return publicPost<SignInResult>('/local-sign-in', { code }, csrf);
}

/** Always `sent` for a form that reached the server: nothing says whether the address exists. */
export function requestPasswordReset(email: string, csrf: string): Promise<PublicAnswer> {
  return publicPost<object>('/reset', { email }, csrf);
}

// ---- The iOS app's approval ------------------------------------------------

/**
 * Whom the app's sign-in would connect: `pending` with the signed-in
 * `account` and the `installation` (from the server's own hostname);
 * `signed_out`; for a request that cannot go ahead `dead`, `used`, `lapsed`,
 * `throttled` or `unavailable`; and the convention's own states. Writes
 * nothing; the page's token comes from the context.
 */
export interface MobileApproval {
  account?: { display_name: string; username: string };
  installation?: string;
}

export function getMobileApproval(request: string): Promise<PublicAnswer & MobileApproval> {
  return publicGet<MobileApproval>('/mobile-approve', { request });
}

/** `redirect` to the app's callback, or one of the view's refusals and the convention's own states. */
export function approveMobile(request: string, csrf: string): Promise<PublicAnswer & SignInResult> {
  return publicPost<SignInResult>('/mobile-approve', { request }, csrf);
}

/** The iOS app's fixed sign-in callback, which its sign-in sheet catches. */
const APP_CALLBACK = { protocol: 'com.cynium.istota.auth:', host: 'complete' };
const APP_CALLBACK_FIELDS = ['code', 'request_id', 'state'];

/**
 * `redirect` as the app's callback for `request`, or null for anything else.
 * The one place a signed-out page leaves for something other than a web
 * address: the scheme and host are fixed, the query carries exactly the three
 * proofs once each, and it names the request this page approved.
 */
export function appCallback(redirect: string | undefined, request: string): string | null {
  if (!redirect) return null;
  let address: URL;
  try {
    address = new URL(redirect);
  } catch {
    return null;
  }
  if (
    address.protocol !== APP_CALLBACK.protocol ||
    address.host !== APP_CALLBACK.host ||
    address.username ||
    address.password ||
    address.pathname ||
    address.hash
  ) {
    return null;
  }
  const keys = [...address.searchParams.keys()].sort();
  if (keys.join(',') !== APP_CALLBACK_FIELDS.join(',')) return null;
  if (address.searchParams.get('request_id') !== request) return null;
  return address.href;
}

// ---- The emailed set-password link -------------------------------------------

/**
 * `pending` with the link's `purpose` (`enrol` for a new account, `reset`),
 * else one `dead` for every link that cannot set a password, `method_off`,
 * and the convention's own states. Writes nothing; the page's token comes
 * from the context.
 */
export interface SetPasswordLink {
  purpose?: 'enrol' | 'reset';
}

export function getSetPasswordLink(token: string): Promise<PublicAnswer & SetPasswordLink> {
  return publicGet<SetPasswordLink>('/set-password', { token });
}

/**
 * `redirect` with the server's landing, which the page navigates to;
 * `mismatch`, and `weak` with the password policy's own `message`, both of
 * which leave the link live; `dead`; `method_off`; the convention's own states.
 */
export interface SetPasswordResult {
  redirect?: string;
  message?: string;
}

export function setPassword(
  token: string,
  password: string,
  confirmPassword: string,
  csrf: string,
): Promise<PublicAnswer & SetPasswordResult> {
  return publicPost<SetPasswordResult>(
    '/set-password',
    { token, password, confirm_password: confirmPassword },
    csrf,
  );
}

// ---- A secret link's address -------------------------------------------------

/** The secret links the page at `/istota/secret` renders. */
export type SecretLinkIntent =
  | 'credential'
  | 'draft_review'
  | 'google_connect'
  | 'job_approval'
  | 'relic_device'
  | 'relic_share';

/** `live` with the link's `intent`, else `dead` and the convention's own states. */
export interface SecretLinkAnswer {
  intent?: SecretLinkIntent;
}

/**
 * Which link `token` is. `lang` is the hint the link's own address carries for
 * a reader who is not English: a `dead` answer, which knows no user, words
 * itself in it when the server lists it; a `live` one reads the user's own
 * setting whatever the hint says.
 */
export function getSecretLink(token: string, lang = ''): Promise<PublicAnswer & SecretLinkAnswer> {
  return publicGet<SecretLinkAnswer>('/secret-link', lang ? { token, lang } : { token });
}

// ---- The credential link -----------------------------------------------------

/** What a credential link stores into, as its page shows it. Never a value. */
export interface CredentialLink {
  name: string;
  /** The hosts it is used on: for a stored credential, the ones it is bound to. */
  hosts: string[];
  /** Whether the name is stored already, so the save replaces its value. */
  existing: boolean;
  asks_username: boolean;
  /** Whether a stored username exists, which an empty field keeps. */
  username_set: boolean;
  display_name: string;
}

/**
 * `pending` (with `credential`, `expires` and `caution`), `dead`,
 * `other_account`, and the convention's own states. `caution` is the fixed
 * line a link not asked for cleanly carries in its chat message too, in the
 * answer's `lang`.
 */
export interface CredentialLinkAnswer {
  credential?: CredentialLink;
  expires?: string;
  caution?: string | null;
}

/**
 * `stored`, `cancelled`, `closed`, `dead`, `other_account`, `error`, the
 * convention's own states, or `retry`: the store refused the value, and says
 * which field (`value`, `username`, or null for neither) in a fixed sentence
 * that never holds what was typed.
 */
export interface CredentialLinkResult {
  field?: 'value' | 'username' | null;
  message?: string;
  tries_left?: number;
}

export function getCredentialLink(token: string): Promise<PublicAnswer & CredentialLinkAnswer> {
  return publicGet<CredentialLinkAnswer>('/credential-link', { token });
}

export function saveCredentialLink(
  token: string,
  value: string,
  username: string,
  csrf: string,
): Promise<PublicAnswer & CredentialLinkResult> {
  return publicPost<CredentialLinkResult>(
    '/credential-link',
    { token, action: 'save', value, username },
    csrf,
  );
}

export function cancelCredentialLink(
  token: string,
  csrf: string,
): Promise<PublicAnswer & CredentialLinkResult> {
  return publicPost<CredentialLinkResult>(
    '/credential-link',
    { token, action: 'cancel', value: '', username: '' },
    csrf,
  );
}

// ---- The Google connect link -------------------------------------------------

/** What a Google connect link would connect, as its page shows it. */
export interface GoogleLink {
  /** The display name of the account the Google account is connected to. */
  account: string;
  /** Each service the consent asks for, with its access level in the answer's `lang`. */
  services: { label: string; level: string }[];
}

/**
 * `pending` (with `google`, `expires` and `caution`), `no_services` and
 * `unavailable` (both leave the link live), `dead`, `other_account`, and the
 * convention's own states.
 */
export interface GoogleLinkAnswer {
  google?: GoogleLink;
  expires?: string;
  caution?: string | null;
}

/**
 * `redirect` with Google's consent address, which the page navigates to;
 * `cancelled`; `no_services`, `unavailable` and `google_unreachable`, which
 * leave the link live; `dead`, `other_account`, and the convention's own states.
 */
export interface GoogleLinkResult {
  redirect?: string;
}

export function getGoogleLink(token: string): Promise<PublicAnswer & GoogleLinkAnswer> {
  return publicGet<GoogleLinkAnswer>('/google-link', { token });
}

export function answerGoogleLink(
  token: string,
  action: 'connect' | 'cancel',
  csrf: string,
): Promise<PublicAnswer & GoogleLinkResult> {
  return publicPost<GoogleLinkResult>('/google-link', { token, action }, csrf);
}

// ---- The link that opens a relic on one device -------------------------------

/** The relic a link opens. A used link answers its address alone. */
export interface RelicLink {
  title?: string;
  address: string;
}

/**
 * `pending` (with `relic`, `expires` and `caution`), `used` (with `relic`),
 * `dead`, `other_account`, and the convention's own states.
 */
export interface RelicDeviceAnswer {
  relic?: RelicLink;
  expires?: string;
  caution?: string | null;
}

/**
 * `redirect` with the relic's address, once this browser has its cookie;
 * `cancelled`; `too_many`, which leaves the link live; `used`, `dead`,
 * `other_account`, and the convention's own states.
 */
export interface RelicDeviceResult {
  redirect?: string;
}

export function getRelicDevice(token: string): Promise<PublicAnswer & RelicDeviceAnswer> {
  return publicGet<RelicDeviceAnswer>('/relic-device', { token });
}

export function answerRelicDevice(
  token: string,
  action: 'allow' | 'cancel',
  csrf: string,
): Promise<PublicAnswer & RelicDeviceResult> {
  return publicPost<RelicDeviceResult>('/relic-device', { token, action }, csrf);
}

/**
 * Whether this browser was let in to the relic at `address` already. Asked
 * there, because its cookie is sent to no other address. The owner's own
 * sign-in does not count: it ends, and a home-screen icon cannot use it.
 */
export async function relicOpensHere(address: string): Promise<boolean> {
  try {
    const answer = await fetch(new URL('version', address).href, {
      cache: 'no-store',
      referrerPolicy: 'no-referrer',
    });
    return answer.ok && ((await answer.json()) as { device?: unknown }).device === true;
  } catch {
    return false;
  }
}

// ---- The link that shares a relic ---------------------------------------------

/** The relic a link would share. The two addresses work as long as the link does. */
export interface RelicToShare {
  title: string;
  /** The page as a visitor gets it. */
  preview: string;
  /** Its HTML, as text. */
  source: string;
  /** Whether it is shared now, with anybody. */
  shared: boolean;
  /** Whom the link would give access. Empty for one that turns the public link on. */
  with: RelicPerson[];
  /** Who can open it now, beside those, and whether a public link can. Both stay as they are. */
  has: RelicPerson[];
  has_link: boolean;
  /** Whether those it is shared with use the entries saved in it together. */
  together: boolean;
}

/** One person or group, by the name the relic's owner knows them by. */
export interface RelicPerson {
  kind: 'user' | 'group';
  name: string;
}

/**
 * `pending` (with `relic`, `expires` and `caution`), `changed` once the relic
 * was saved again, `nobody` once none of the people the link names can be given
 * access, `dead`, `other_account`, and the convention's own states.
 */
export interface RelicShareAnswer {
  relic?: RelicToShare;
  expires?: string;
  caution?: string | null;
}

/**
 * `shared` with the `address`, and whether it is `sent` to the user's chat too:
 * the public one, or the relic's own when it was shared `with` people.
 * `cancelled`; `changed`, `nobody`, `dead`, `other_account`, and the
 * convention's own states.
 */
export interface RelicShareResult {
  address?: string;
  with?: RelicPerson[];
  sent?: boolean;
}

export type ShareVersion = 'this' | 'later';
export type ShareDays = '7' | '30' | 'none';

export function getRelicShare(token: string): Promise<PublicAnswer & RelicShareAnswer> {
  return publicGet<RelicShareAnswer>('/relic-share', { token });
}

export function answerRelicShare(
  token: string,
  action: 'share' | 'cancel',
  choices: { version: ShareVersion; days: ShareDays },
  csrf: string,
): Promise<PublicAnswer & RelicShareResult> {
  return publicPost<RelicShareResult>('/relic-share', { token, action, ...choices }, csrf);
}

// ---- The held-mail review link ---------------------------------------------

/** A held draft as the review page reads it: raw values, rendered as text. */
export interface DraftReview {
  from: string;
  to: string[];
  cc: string[];
  bcc: string[];
  subject: string;
  hold_reason: string;
  html: boolean;
  /** The stored body: for an HTML draft, its source. What is sent. */
  body: string;
  /** An HTML draft's readable text; null for plain text. */
  text: string | null;
  /** Every address an HTML draft loads or links to. */
  urls: DraftUrl[];
  /** False when `urls` may be missing an address. */
  urls_complete: boolean;
  attachments: string[];
  digest: string;
}

/**
 * `pending` (with `draft` and `expires`, the expiry in the answer's `lang`),
 * `resolved`, `dead`, `other_account`;
 * after an answer also `sent`, `discarded`, `changed`, `changed_while_sending`,
 * `send_failed`, `sent_unrecorded`; and the convention's own `forbidden`,
 * `expired`, `invalid_request`, `error` and `unreachable`.
 */
export interface DraftReviewAnswer {
  draft?: DraftReview;
  expires?: string;
}

export function getDraftReview(token: string): Promise<PublicAnswer & DraftReviewAnswer> {
  return publicGet<DraftReviewAnswer>('/draft-review', { token });
}

export function answerDraftReview(
  token: string,
  action: 'send' | 'discard',
  digest: string,
  csrf: string,
): Promise<PublicAnswer> {
  return publicPost<object>('/draft-review', { token, action, digest }, csrf);
}

/** The review's draft in the shape `DraftCard` takes. */
export function draftCardShape(draft: DraftReview): OutboundDraft {
  return {
    id: 0,
    status: 'pending',
    from_line: draft.from,
    to: draft.to,
    cc: draft.cc,
    bcc: draft.bcc,
    subject: draft.subject,
    hold_reason: draft.hold_reason,
    html: draft.html,
    body: draft.body,
    text: draft.text,
    urls: draft.urls,
    urls_complete: draft.urls_complete,
    attachments: draft.attachments,
  };
}

// ---- A scheduled job's approval link ----------------------------------------

/**
 * A job's text as the approval page shows it: `egress.SHOWN_COLUMNS`, with what a
 * browser would not draw spelled out as `\u{…}` and `hidden_characters` saying so.
 */
export interface JobApprovalText {
  prompt: string;
  command: string;
  skill: string;
  skill_args: string;
  publish_shared_kv: string;
  send_mail: '' | 'held' | 'policy';
  precheck: string;
  mail_posture: '' | 'correspondent' | 'owner';
  hidden_characters: boolean;
  publish_shared_kv_trusted: boolean;
  mail_posture_effective: 'correspondent' | 'owner';
  mail_posture_default: 'correspondent' | 'owner';
}

/** One scheduled job and its open declared requests, as the approval page shows them. */
export interface JobApproval {
  job_id: number;
  name: string;
  cron: string;
  /** ISO 8601, or null when the scheduler is not firing the job. */
  next_run_at: string | null;
  /** The open declared set: hosts, `skill:` entries and a raised reach, sorted. */
  entries: string[];
  job: JobApprovalText;
  /** The declared skills that reach past any host list. */
  unbounded: string[];
  /** `open` or `public` when the set raises the job's reach. */
  reach: 'open' | 'public' | null;
  /** What the POST sends back, so a set or text that moved since refuses. */
  set_digest: string;
  /** The reader's session is the link user's, so the page may link to Settings. */
  signed_in: boolean;
}

/**
 * `pending` (with `job_approval` and `expires`, the expiry in the answer's
 * `lang`), `decided` (nothing left to decide; the link is not spent), `dead`,
 * `other_account`, and the convention's own states.
 */
export interface JobApprovalAnswer {
  job_approval?: JobApproval;
  expires?: string;
}

/**
 * `approved` or `denied`; `changed` (409) when the set or text moved since the
 * page loaded, `decided` (409) when nothing is left, `refused` (400) with the
 * fixed `message` of an entry the deployment does not allow, none of which spends
 * the link; `dead`, `other_account`, and the convention's own states.
 */
export interface JobApprovalResult {
  message?: string;
}

export function getJobApproval(token: string): Promise<PublicAnswer & JobApprovalAnswer> {
  return publicGet<JobApprovalAnswer>('/job-approval', { token });
}

export function answerJobApproval(
  token: string,
  action: 'approve' | 'deny',
  setDigest: string,
  csrf: string,
): Promise<PublicAnswer & JobApprovalResult> {
  return publicPost<JobApprovalResult>(
    '/job-approval',
    { token, action, set_digest: setDigest },
    csrf,
  );
}
