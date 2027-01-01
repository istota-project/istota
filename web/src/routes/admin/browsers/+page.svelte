<script lang="ts">
  import { base } from '$app/paths';
  import { getAdminBrowsers, type AdminBrowsers } from '$lib/api';
  import BrowserConsole from '$lib/admin/browsers/BrowserConsole.svelte';
  import { createUrlSelection } from '$lib/navigation/urlSelection.svelte';
  import {
    Button,
    Card,
    DataTable,
    type DataTableColumn,
    Disclosure,
    LoadState,
    Timestamp,
    ShellScrollReset,
  } from '@minot/ui';

  let report = $state<AdminBrowsers | null>(null);
  let loading = $state(true);
  let failed = $state(false);
  let consoleUser = $state<string | null>(null);
  // Whether the entry behind the console is this page's list, so leaving can
  // go back to it rather than push a list entry over the console's.
  let listBehind = false;

  const listHref = `${base}/admin/browsers`;

  const selection = createUrlSelection<{ user: string | null }>({
    key: 'adminBrowser',
    params: ['user'],
    encode: ({ user }): Record<string, string> => (user ? { user } : {}),
    decode: (params) => ({ user: params.user || null }),
    read: () => ({ user: consoleUser }),
    apply: ({ user }) => {
      listBehind = user !== null && consoleUser === null;
      consoleUser = user;
    },
  });

  // A pushed list entry would leave the console's entry behind it, and Back
  // would reopen the console and ask for another step-up.
  function leaveConsole() {
    if (listBehind) {
      listBehind = false;
      history.back();
    } else {
      selection.replace({ user: null });
    }
  }
  selection.start();
  // A deep link opens the console whatever the list says: the relay, not the
  // daemon's record, decides whether the browser is running.
  consoleUser = selection.current()?.user ?? null;

  function idle(seconds: number): string {
    const total = Math.floor(seconds);
    if (total < 60) return `${total}s`;
    if (total < 3600) return `${Math.floor(total / 60)}m ${total % 60}s`;
    return `${Math.floor(total / 3600)}h ${Math.floor((total % 3600) / 60)}m`;
  }

  let listing = $derived(consoleUser === null);

  // The list polls only while it is on screen: an open console stops it, and
  // going back starts it again with a fresh read.
  $effect(() => {
    if (!listing) return;
    let closed = false;
    let timer: ReturnType<typeof setTimeout>;
    async function load() {
      try {
        const next = await getAdminBrowsers();
        if (!closed) {
          report = next;
          failed = false;
        }
      } catch {
        if (!closed) {
          report = null;
          failed = true;
        }
      } finally {
        if (!closed) {
          loading = false;
          timer = setTimeout(load, 10_000);
        }
      }
    }
    void load();
    return () => {
      closed = true;
      clearTimeout(timer);
    };
  });

  type Instance = AdminBrowsers['instances'][number];

  const columns: DataTableColumn<Instance>[] = [
    { key: 'user', label: 'User', value: (i) => i.user, grow: true, primary: true },
    {
      key: 'slot',
      label: 'Slot',
      value: (i) => i.slot,
      width: '4rem',
      numeric: true,
      class: 'col-slot',
    },
    {
      key: 'idle',
      label: 'Idle',
      value: (i) => idle(i.idle_seconds),
      width: '5rem',
      numeric: true,
    },
    { key: 'console', label: 'Console', value: () => null, width: '5.5rem', align: 'end' },
  ];
</script>

{#snippet cell(instance: Instance, col: DataTableColumn<Instance>)}
  {#if col.key === 'console'}
    <Button
      variant="secondary"
      size="sm"
      ariaLabel={`View ${instance.user}'s browser`}
      onclick={() => selection.push({ user: instance.user })}>View</Button
    >
  {:else}
    {col.value(instance)}
  {/if}
{/snippet}

<ShellScrollReset key={consoleUser} />

{#if consoleUser !== null}
  {#key consoleUser}
    <BrowserConsole user={consoleUser} backHref={listHref} onExit={leaveConsole} />
  {/key}
{:else}
  <div class="settings admin-page browsers-page card-pane">
    <LoadState
      {loading}
      error={failed || report?.status === 'unavailable' ? 'Browser service is unavailable.' : null}
      loadingLabel="Loading browsers…"
    >
      {#if report?.status === 'disabled'}
        <div class="center-msg">Browser service is disabled.</div>
      {:else if report}
        <Disclosure variant="card" summary="Browsers start on demand">
          <p>
            Browse with a retained session to make a browser available here. The scheduler reads the
            browser pool every 15 seconds and this page refreshes every ten, without starting
            browsers or keeping idle browsers alive.
          </p>
          <p>
            View opens the user's browser in this page. Each console asks you to confirm with your
            password or a mailed code first. Working in the console does not keep a browser alive:
            without browse activity it still closes when its idle time runs out.
          </p>
        </Disclosure>
        {#if report.instances.length === 0}
          <Card><p class="caption">No live browsers.</p></Card>
        {:else}
          <Card title="Live browsers">
            <DataTable
              {columns}
              rows={report.instances}
              {cell}
              rowKey={(i) => i.user}
              label="Live browsers"
              bleed
              onCard
            />
          </Card>
        {/if}
        {#if report.as_of}
          <p class="caption">
            As of <Timestamp
              value={report.as_of}
              format="time"
              options={{ hour: 'numeric', minute: '2-digit', second: '2-digit' }}
            />
          </p>
        {/if}
      {/if}
    </LoadState>
  </div>
{/if}

<style>
  /* On a phone the user's name needs the slot's room. */
  @container settings (max-width: 34rem) {
    .browsers-page :global(.col-slot) {
      display: none;
    }
  }
</style>
