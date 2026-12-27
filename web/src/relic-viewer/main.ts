// The page around a relic (`GET /istota/relics/<id>/`), built by
// `vite.render.config.ts` into `build-render/relic-viewer/` and served by
// `istota/relics/routes.py`. It runs under `policy.viewer_headers`: no inline
// script or style, and one address it may frame.

import '@minot/ui/styles.css';
import '$lib/styles/app-tokens.css';
import { mount } from 'svelte';
import { get } from 'svelte/store';
import { applyTheme, theme } from '$lib/stores/theme';
import Message from './Message.svelte';
import Viewer from './Viewer.svelte';
import { forgetLaunchKey, readView } from './view';
import { wayBack } from './way-back';

forgetLaunchKey();
const main = document.querySelector('main')!;
const view = readView(main);
applyTheme(get(theme));
const back = wayBack();
if (view.state === 'open') {
  main.replaceChildren();
  mount(Viewer, {
    target: main,
    props: {
      view,
      back,
      reload: () => location.reload(),
      leave: (address) => location.assign(address),
    },
  });
} else {
  main.remove();
  mount(Message, { target: document.body, props: { view, back } });
}
