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
}

export type MessageView =
  | { state: 'refused'; bot_name: string; sign_in: string }
  | { state: 'old_browser'; bot_name: string }
  | { state: 'missing'; bot_name: string };

export type View = OpenView | MessageView;

export function readView(main: HTMLElement): View {
  return JSON.parse(main.dataset.view ?? '') as View;
}
