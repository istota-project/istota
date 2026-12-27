// What `istota/relics/viewer.py` wrote into the page for this script to show.

export interface OpenView {
  state: 'open';
  title: string;
  sandbox: string;
  /** The version the frame was loaded with, compared with what `check` answers. */
  version: string;
  document: string;
  data: string;
  check: string;
  sign_in: string;
  /** Open because this browser was let in, not by the owner's own sign-in. */
  device: boolean;
}

export type MessageView =
  | { state: 'refused'; bot_name: string; sign_in: string }
  | { state: 'old_browser'; bot_name: string }
  | { state: 'missing'; bot_name: string };

export type View = OpenView | MessageView;

/** The address a home-screen icon opens has the key the server just took for a cookie. */
export function forgetLaunchKey(): void {
  if (location.search) history.replaceState(null, '', location.pathname);
}

export function readView(main: HTMLElement): View {
  return JSON.parse(main.dataset.view ?? '') as View;
}
