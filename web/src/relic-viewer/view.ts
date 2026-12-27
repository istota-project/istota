// What the server wrote into the page for this script to show: the relic at its
// own address (`istota/relics/routes.py`), or at a link's and in the preview
// (`istota/relics/share_routes.py`). It says what the page can do, and not who
// is looking.

/** Under the frame, where the page can neither draw it nor cover it. */
export type Line =
  /** Opened by a link somebody was sent; the bot's name. */
  | { kind: 'link'; name: string }
  /** The owner's look at what a link would show. */
  | { kind: 'preview' }
  /** Shared with whoever is signed in; the owner's name. */
  | { kind: 'reader'; name: string }
  /** The same, and its entries are the owner's own. */
  | { kind: 'reader_together'; name: string }
  /** The owner's page, whose entries that many of each see and change. */
  | { kind: 'owner_together'; people: number; groups: number };

/** "2 people and 1 group". The server sends no line for none of both. */
export function audience(people: number, groups: number): string {
  const counts = [
    people > 0 && (people === 1 ? '1 person' : `${people} people`),
    groups > 0 && (groups === 1 ? '1 group' : `${groups} groups`),
  ];
  return counts.filter(Boolean).join(' and ');
}

export interface OpenView {
  state: 'open';
  title: string;
  sandbox: string;
  document: string;
  /** Where the server takes what is entered. Without it this browser keeps that, or nothing does. */
  data?: string;
  /** The server's count of changes to it. Another number is somebody else's change. */
  data_version?: number;
  /** What this browser keeps the entries under, without `data`. Never told to the page. */
  shared?: string;
  /** What to ask for a newer version, which answers with one to compare with `version`. */
  check?: string;
  version?: string;
  sign_in?: string;
  /** Open because this browser was let in, not by a sign-in. */
  device?: boolean;
  line?: Line;
}

export type MessageView =
  | { state: 'refused'; bot_name: string; sign_in: string }
  | { state: 'old_browser'; bot_name: string }
  | { state: 'missing'; bot_name: string }
  | { state: 'ended'; bot_name: string };

export type View = OpenView | MessageView;

/** The address a home-screen icon opens has the key the server just took for a cookie. */
export function forgetLaunchKey(): void {
  if (location.search) history.replaceState(null, '', location.pathname);
}

export function readView(main: HTMLElement): View {
  return JSON.parse(main.dataset.view ?? '') as View;
}
