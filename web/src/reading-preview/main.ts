// The reading components on a page of their own, for the eye: no screen shows
// a mail with them yet. `vite-mock-reading.ts` serves it on the mock dev server
// alone, at `/istota/mock/reading/`, and no route imports it, so it is in no
// build.

import '../app.css';
import { mount } from 'svelte';
import { get } from 'svelte/store';
import { applyTheme, theme } from '$lib/stores/theme';
import Preview from './Preview.svelte';

applyTheme(get(theme));
mount(Preview, { target: document.getElementById('preview')! });
