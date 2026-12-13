import { writable } from 'svelte/store';

/** Client-side account name filter text, shared by the two statements. */
export const accountFilter = writable('');

/** Whether the statements list accounts with nothing in the period. */
export const showEmptyAccounts = writable(false);
