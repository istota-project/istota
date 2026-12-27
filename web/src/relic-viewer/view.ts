// What `istota/relics/viewer.py` wrote into the page for this script to show.
// The shared view is `istota/relics/share_routes.py`'s.

export interface OpenView {
  state: 'open';
  title: string;
  sandbox: string;
  /** The version the frame was loaded with, compared with what `check` answers. */
  version: string;
  /** The same for what is saved in it. Another number is another device's change. */
  data_version: number;
  document: string;
  data: string;
  check: string;
  sign_in: string;
  /** Open because this browser was let in, not by the owner's own sign-in. */
  device: boolean;
}

/** Opened by a link somebody was sent, or its owner's look at it before sharing. */
export interface SharedView {
  state: 'open';
  title: string;
  sandbox: string;
  document: string;
  bot_name: string;
  /** The share's id, which names what this browser keeps for it; null in the owner's preview. */
  shared: string | null;
}

export type MessageView =
  | { state: 'refused'; bot_name: string; sign_in: string }
  | { state: 'old_browser'; bot_name: string }
  | { state: 'missing'; bot_name: string }
  | { state: 'ended'; bot_name: string };

export type View = OpenView | SharedView | MessageView;

/** The address a home-screen icon opens has the key the server just took for a cookie. */
export function forgetLaunchKey(): void {
  if (location.search) history.replaceState(null, '', location.pathname);
}

export function readView(main: HTMLElement): View {
  return JSON.parse(main.dataset.view ?? '') as View;
}
