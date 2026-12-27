<script lang="ts">
  import { base } from '$app/paths';
  import { goto } from '$app/navigation';
  import { page } from '$app/state';
  import { onMount, tick } from 'svelte';
  import { onDocumentVisible } from '@minot/ui/ui/visibility';
  import { loadSetting } from '@minot/ui/ui/persisted';
  import {
    createPlace,
    deletePlace,
    dismissCluster,
    updatePlace,
    getPlaceStats,
    type DiscoveredCluster,
    type Place,
    type PlaceStats,
  } from '$lib/api';
  import {
    locationPlaces,
    visiblePlaces,
    placeSearchResults,
    placesAnchor,
    placesQuery,
    locationPlacesNearby,
    locationPlacesUnvisited,
    isNearby,
    reloadPlaces,
    mapFlyTo,
    selectedPlaceId as selectedPlaceIdStore,
    onPlaceMove as onPlaceMoveStore,
    onPlaceSelect as onPlaceSelectStore,
    onPlaceDeselect as onPlaceDeselectStore,
    pickingPlace as pickingPlaceStore,
    requestNewPlace as requestNewPlaceStore,
    bumpDiscoverDirty,
  } from '$lib/stores/location';
  import PlaceForm from '$lib/components/location/PlaceForm.svelte';
  import {
    Icon,
    AppShell,
    ShellHeader,
    Sidebar,
    SidebarToggle,
    CategoryGroup,
    ListRow,
    HeaderNav,
    IconButton,
    Chip,
    EmptyState,
    Timestamp,
    HeaderSave,
    Input,
  } from '@minot/ui';
  import { Cog, Pencil, Search, X } from '@lucide/svelte';
  import { formatMinutes } from '@minot/ui/dateFormat';
  import { notifyError } from '@minot/ui/stores/notices';
  import { formatDistance } from '$lib/format';
  import { LOCAL_RADIUS_KM } from '$lib/location-constants';
  import type { MapPoi } from '$lib/location/mapPois';

  let { children } = $props();

  let places = $derived($locationPlaces);
  let anchor = $derived($placesAnchor);
  let searching = $derived($placeSearchResults.active);
  let nearbyApplies = $derived($locationPlacesNearby && anchor !== null);
  let filtering = $derived(searching || nearbyApplies || $locationPlacesUnvisited);
  // While searching the list is the matches alone; the selected place the map
  // keeps (visiblePlaces) is not one of them unless it matched.
  let listedCount = $derived(
    searching ? $placeSearchResults.results.length : $visiblePlaces.length,
  );
  let sidebarTitle = $derived(filtering ? `Places · ${listedCount} of ${places.length}` : 'Places');

  const STALE_ANCHOR_MS = 24 * 60 * 60 * 1000;
  let anchorStale = $derived.by(() => {
    const at = anchor?.timestamp ? Date.parse(anchor.timestamp) : NaN;
    return Number.isFinite(at) && Date.now() - at > STALE_ANCHOR_MS;
  });

  let filterEmptyMessage = $derived.by(() => {
    if (searching || places.length === 0 || $visiblePlaces.length > 0) return null;
    if (nearbyApplies && !places.some(isNearby)) return `No places within ${LOCAL_RADIUS_KM} km`;
    return nearbyApplies ? 'All nearby places visited' : 'All places visited';
  });

  function showAllPlaces() {
    locationPlacesNearby.set(false);
    locationPlacesUnvisited.set(false);
  }

  function handleSearchKey(e: KeyboardEvent) {
    if (e.key === 'Escape' && $placesQuery !== '') {
      e.preventDefault();
      placesQuery.set('');
    } else if (e.key === 'Enter') {
      const first = $placeSearchResults.results[0];
      if (!first) return;
      e.preventDefault();
      // handlePlaceClick toggles; Enter on the open place keeps it open.
      if (selectedPlace?.id === first.id) $mapFlyTo?.(first.lat, first.lon, 15);
      else handlePlaceClick(first);
    }
  }
  let sidebarOpen = $state(false);
  let selectedPlace: Place | null = $state(null);
  let placeStats: PlaceStats | null = $state(null);
  let statsLoading = $state(false);
  let editingPlace: Place | null = $state(null);

  let picking = $state(false);
  let creating: { lat: number; lon: number; cluster?: DiscoveredCluster; poi?: MapPoi } | null =
    $state(null);
  let createError = $state('');

  $effect(() => {
    pickingPlaceStore.set(picking);
  });

  $effect(() => {
    requestNewPlaceStore.set((args) => {
      picking = false;
      creating = args;
    });
    return () => requestNewPlaceStore.set(undefined);
  });

  function isActive(path: string): boolean {
    return page.url.pathname.startsWith(`${base}${path}`);
  }

  function isExactActive(path: string): boolean {
    const current = page.url.pathname;
    return current === `${base}${path}` || current === `${base}${path}/`;
  }

  const navItems = $derived([
    { href: `${base}/location`, label: 'Today', active: isExactActive('/location') },
    { href: `${base}/location/history`, label: 'History', active: isActive('/location/history') },
  ]);

  const onSettings = $derived(page.url.pathname.startsWith(`${base}/location/settings`));

  function toggleSettings() {
    if (onSettings) goto(`${base}/location`);
    else goto(`${base}/location/settings`);
  }

  function startPicking() {
    if (creating) return;
    picking = !picking;
    if (picking) sidebarOpen = false;
  }

  function closeCreate() {
    creating = null;
    createError = '';
  }

  async function handleCreate(data: {
    name: string;
    lat: number;
    lon: number;
    radius_meters: number;
    category: string;
    notes: string;
  }) {
    await createPlace(data);
    closeCreate();
    await reloadPlaces();
    bumpDiscoverDirty();
  }

  async function handleDismissCluster(data: { lat: number; lon: number; radius_meters: number }) {
    try {
      await dismissCluster(data);
      closeCreate();
      bumpDiscoverDirty();
    } catch (e) {
      createError = e instanceof Error ? e.message : 'Failed to dismiss';
    }
  }

  async function handlePlaceClick(place: Place, opts: { move?: boolean; toggle?: boolean } = {}) {
    if (opts.move !== false) $mapFlyTo?.(place.lat, place.lon, 15);

    if (selectedPlace?.id === place.id) {
      if (opts.toggle === false) return;
      selectedPlace = null;
      placeStats = null;
      return;
    }

    selectedPlace = place;
    placeStats = null;
    statsLoading = true;
    try {
      placeStats = await getPlaceStats(place.id);
    } catch {
      placeStats = null;
    } finally {
      statsLoading = false;
    }
  }

  function closePlace() {
    selectedPlace = null;
    placeStats = null;
    // A deep-linked place is selected through the store alone.
    selectedPlaceIdStore.set(null);
  }

  // Each category group's open state, held here rather than in the group so a
  // place selected on the map can open a collapsed group to show its row.
  // Only the caret saves, so a group opened that way is closed again next time.
  let openGroups: Record<string, boolean> = $state({});
  const groupKey = (category: string) => `location:section:${category}`;

  function groupOpen(category: string): boolean {
    return openGroups[category] ?? loadSetting<unknown>(groupKey(category), true) !== false;
  }

  function prefersReducedMotion(): boolean {
    return window.matchMedia?.('(prefers-reduced-motion: reduce)').matches === true;
  }

  async function revealPlaceRow(place: Place) {
    if (!searching) openGroups[place.category || 'other'] = true;
    await tick();
    const row = document.querySelector(`[data-place-id="${place.id}"]`);
    // jsdom has no scrollIntoView.
    if (row && typeof row.scrollIntoView === 'function') {
      row.scrollIntoView({
        block: 'nearest',
        behavior: prefersReducedMotion() ? 'auto' : 'smooth',
      });
    }
  }

  // minot's Sidebar is a closed drawer at this width, so the stats panel a map
  // tap opens would be out of sight.
  function sidebarIsDrawer(): boolean {
    return window.matchMedia?.('(max-width: 768px)').matches === true;
  }

  // A place clicked on the map is already on screen, so the map stays put and
  // the click toggles like its sidebar row. A deep link opens the place and
  // moves the map to it.
  function selectPlace(place: Place, opts: { fromMap?: boolean } = {}) {
    const opening = selectedPlace?.id !== place.id;
    if (opts.fromMap) void handlePlaceClick(place, { move: false });
    else void handlePlaceClick(place, { toggle: false });
    if (!opening) return;
    if (opts.fromMap && sidebarIsDrawer()) sidebarOpen = true;
    void revealPlaceRow(place);
  }

  $effect(() => {
    onPlaceSelectStore.set(selectPlace);
    onPlaceDeselectStore.set(closePlace);
    return () => {
      onPlaceSelectStore.set(undefined);
      onPlaceDeselectStore.set(undefined);
    };
  });

  function handleEditPlace(place: Place) {
    editingPlace = place;
  }

  async function handleEditSave(data: {
    name: string;
    lat: number;
    lon: number;
    radius_meters: number;
    category: string;
    notes: string;
  }) {
    if (!editingPlace) return;
    await updatePlace(editingPlace.id, data);
    editingPlace = null;
    selectedPlace = null;
    placeStats = null;
    await reloadPlaces();
  }

  async function handleDeletePlace(place: Place) {
    // Closed on a failure too: the notice is drawn under an open dialog.
    if (editingPlace?.id === place.id) editingPlace = null;
    try {
      await deletePlace(place.id);
    } catch {
      notifyError(`Couldn't delete ${place.name}.`);
      return;
    }
    if (selectedPlace?.id === place.id) {
      selectedPlace = null;
      placeStats = null;
    }
    locationPlaces.update((places) => places.filter((p) => p.id !== place.id));
    // The row is gone from the list whether or not the refresh gets through.
    await reloadPlaces().catch(() => {});
  }

  let groupedPlaces = $derived.by(() => {
    const groups: Record<string, Place[]> = {};
    for (const p of $visiblePlaces) {
      const cat = p.category || 'other';
      if (!groups[cat]) groups[cat] = [];
      groups[cat].push(p);
    }
    return Object.entries(groups).sort(([a], [b]) => a.localeCompare(b));
  });

  const formatDuration = (minutes: number | null) => formatMinutes(minutes, '—');

  async function handlePlaceMove(placeId: number, lat: number, lon: number) {
    try {
      try {
        await updatePlace(placeId, { lat, lon });
      } catch (e) {
        notifyError("Couldn't move the place.");
        throw e;
      }
      await reloadPlaces();
      if (selectedPlace?.id === placeId) {
        placeStats = null;
        statsLoading = true;
        try {
          placeStats = await getPlaceStats(placeId);
        } catch {
          placeStats = null;
        } finally {
          statsLoading = false;
        }
      }
    } catch {
      await reloadPlaces();
    }
  }

  $effect(() => {
    selectedPlaceIdStore.set(selectedPlace?.id ?? null);
  });

  $effect(() => {
    onPlaceMoveStore.set(handlePlaceMove);
    return () => onPlaceMoveStore.set(undefined);
  });

  onMount(() => {
    reloadPlaces().catch(() => {});
    return onDocumentVisible(() => reloadPlaces().catch(() => {}));
  });
</script>

{#snippet distance(place: Place)}
  {#if place.distance_m !== undefined}
    <span class="caption num">{formatDistance(place.distance_m)}</span>
  {/if}
{/snippet}

<AppShell>
  {#snippet header()}
    <ShellHeader
      title="Location"
      onTitleClick={onSettings ? undefined : () => (sidebarOpen = !sidebarOpen)}
      titleActionLabel="open places"
    >
      {#snippet leading()}
        {#if !onSettings}
          <SidebarToggle
            open={sidebarOpen}
            label="Places"
            count={listedCount}
            onclick={() => (sidebarOpen = !sidebarOpen)}
          />
        {/if}
      {/snippet}
      {#snippet nav()}
        <HeaderNav items={navItems} ariaLabel="Location section" />
      {/snippet}
      {#snippet tools()}
        <!-- Ahead of the cog, so the cog keeps the bar's right edge and stays
			     put whether or not the open page offers a save. Renders nothing
			     unless one is registered. -->
        <HeaderSave />
        <Chip icon checked={onSettings} onclick={toggleSettings} title="Location settings">
          <Icon icon={Cog} size="sm" />
        </Chip>
      {/snippet}
    </ShellHeader>
  {/snippet}

  {#snippet sidebar()}
    {#if !onSettings}
      <Sidebar
        title={sidebarTitle}
        count={filtering ? undefined : places.length}
        open={sidebarOpen}
        onClose={() => (sidebarOpen = false)}
      >
        {#snippet extras()}
          <div class="sidebar-actions">
            {#snippet searchIcon()}<Icon icon={Search} size="sm" />{/snippet}
            <Input
              type="search"
              size="toolbar"
              clearable
              prefix={searchIcon}
              aria-label="Search places"
              placeholder="Search places"
              value={$placesQuery}
              oninput={(e) => placesQuery.set(e.currentTarget.value)}
              onkeydown={handleSearchKey}
            />
            <button
              class="new-place-btn"
              class:active={picking}
              onclick={startPicking}
              type="button"
              title={picking ? 'Click anywhere on the map to set the location' : 'Add a new place'}
            >
              {picking ? 'Click on map…' : '+ New place'}
            </button>
            {#if createError}
              <div class="action-error">{createError}</div>
            {/if}
            <div class="place-filters">
              <div class="place-filter-row" role="group" aria-label="Filter places">
                <Chip
                  class="place-filter"
                  checked={searching ? $locationPlacesNearby : nearbyApplies}
                  disabled={searching || anchor === null}
                  title={searching
                    ? 'Search looks through all places'
                    : anchor === null
                      ? 'No tracker position yet'
                      : `Only places within ${LOCAL_RADIUS_KM} km of your last position`}
                  onclick={() => locationPlacesNearby.update((on) => !on)}>Nearby</Chip
                >
                <Chip
                  class="place-filter"
                  checked={$locationPlacesUnvisited}
                  disabled={searching}
                  title={searching
                    ? 'Search looks through all places'
                    : 'Only places with no recorded visit'}
                  onclick={() => locationPlacesUnvisited.update((on) => !on)}>Not visited</Chip
                >
              </div>
              <!-- Always rendered at two lines' height, so switching the filters,
                   or a search starting, never moves the list below it. -->
              <p class="place-scope caption">
                {#if searching}
                  Searching all places
                {:else if anchor === null}
                  No tracker position yet
                {:else if nearbyApplies}
                  Within {LOCAL_RADIUS_KM} km of your last position{#if anchorStale}
                    · <Timestamp value={anchor.timestamp} format="relative" />{/if}
                {:else}
                  All places
                {/if}
              </p>
            </div>
          </div>

          {#if selectedPlace && (statsLoading || placeStats)}
            <div class="stats-panel">
              <div class="stats-header">
                <span class="stats-name title-card">{selectedPlace.name}</span>
                <div class="stats-actions">
                  <IconButton
                    class="stats-edit"
                    touchTarget
                    size="sm"
                    label="Edit place"
                    onclick={() => handleEditPlace(selectedPlace!)}
                    title="Edit place"
                    icon={Pencil}
                  />
                  <IconButton
                    class="stats-close"
                    touchTarget
                    size="sm"
                    label="Close place stats"
                    onclick={closePlace}
                    icon={X}
                  />
                </div>
              </div>
              {#if selectedPlace.notes}
                <div class="stats-notes">{selectedPlace.notes}</div>
              {/if}
              {#if statsLoading}
                <div class="stats-loading">Loading...</div>
              {:else if placeStats && placeStats.total_visits > 0}
                <div class="stats-grid">
                  <div class="stat">
                    <span class="stat-value num">{placeStats.total_visits}</span>
                    <span class="stat-label caption"
                      >{placeStats.total_visits === 1 ? 'visit' : 'visits'}</span
                    >
                  </div>
                  <div class="stat">
                    <span class="stat-value num">{formatDuration(placeStats.avg_duration_min)}</span
                    >
                    <span class="stat-label caption">avg</span>
                  </div>
                  <div class="stat">
                    <span class="stat-value num"
                      >{formatDuration(placeStats.longest_visit_min)}</span
                    >
                    <span class="stat-label caption">longest</span>
                  </div>
                  <div class="stat">
                    <span class="stat-value num"
                      >{formatDuration(placeStats.total_duration_min)}</span
                    >
                    <span class="stat-label caption">total</span>
                  </div>
                </div>
                <div class="stats-dates caption">
                  <span>First: <Timestamp value={placeStats.first_visit} empty="—" /></span>
                  <span>Last: <Timestamp value={placeStats.last_visit} empty="—" /></span>
                </div>
              {:else}
                <EmptyState size="sm">No visits recorded</EmptyState>
              {/if}
            </div>
          {/if}
        {/snippet}

        {#if searching}
          {#each $placeSearchResults.results as place (place.id)}
            <ListRow
              density="sm"
              active={selectedPlace?.id === place.id}
              onclick={() => handlePlaceClick(place)}
              data-place-id={place.id}
            >
              {place.name}
              {#snippet badge()}{@render distance(place)}{/snippet}
              {#snippet meta()}<span class="caption">{place.category || 'other'}</span>{/snippet}
            </ListRow>
          {:else}
            <EmptyState size="sm">No places match “{$placesQuery.trim()}”</EmptyState>
          {/each}
        {:else if filterEmptyMessage}
          <EmptyState size="sm" actionLabel="Show all" onaction={showAllPlaces}>
            {filterEmptyMessage}
          </EmptyState>
        {:else}
          {#each groupedPlaces as [category, catPlaces] (category)}
            <CategoryGroup
              label={category}
              count={catPlaces.length}
              collapsible
              storageKey={groupKey(category)}
              bind:open={() => groupOpen(category), (open) => (openGroups[category] = open)}
            >
              {#each catPlaces as place (place.id)}
                <ListRow
                  density="sm"
                  active={selectedPlace?.id === place.id}
                  onclick={() => handlePlaceClick(place)}
                  data-place-id={place.id}
                >
                  {place.name}
                  {#snippet badge()}{@render distance(place)}{/snippet}
                </ListRow>
              {/each}
            </CategoryGroup>
          {/each}
        {/if}
      </Sidebar>
    {/if}
  {/snippet}

  {@render children()}
</AppShell>

{#if editingPlace}
  <PlaceForm
    place={editingPlace}
    onSave={handleEditSave}
    onDelete={handleDeletePlace}
    onCancel={() => (editingPlace = null)}
  />
{/if}

{#if creating}
  <PlaceForm
    cluster={creating.cluster}
    initialLat={creating.lat}
    initialLon={creating.lon}
    initialName={creating.poi?.name}
    initialCategory={creating.poi?.category}
    onSave={handleCreate}
    onCancel={closeCreate}
    onDismiss={creating.cluster ? handleDismissCluster : undefined}
  />
{/if}

<style>
  .sidebar-actions {
    padding: 0 var(--space-3) var(--space-2);
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
    flex-shrink: 0;
  }

  .new-place-btn {
    background: var(--surface-card);
    border: 1px solid var(--border-default);
    color: var(--text-muted);
    font: inherit;
    font-size: var(--text-xs);
    padding: var(--space-2) var(--space-2);
    border-radius: var(--radius-pill);
    cursor: pointer;
    text-align: center;
    transition:
      color var(--transition-fast),
      border-color var(--transition-fast);
  }

  .new-place-btn:hover {
    color: var(--text-primary);
    border-color: var(--border-hover);
  }

  .new-place-btn.active {
    color: var(--accent-amber);
    border-color: var(--accent-amber);
  }

  .place-filters {
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
  }

  /* Two equal halves spanning the column, so the pair lines up with the
     "+ New place" button above. */
  .place-filter-row {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: var(--space-2);
  }

  .place-filter-row :global(.place-filter) {
    justify-content: center;
  }

  .place-scope {
    margin: 0;
    line-height: var(--leading-snug);
    min-height: calc(2em * var(--leading-snug));
  }

  .action-error {
    font-size: var(--text-xs);
    color: var(--status-danger-fg);
  }

  .stats-panel {
    border-bottom: 1px solid var(--border-subtle);
    padding: var(--space-2) var(--space-3);
    flex-shrink: 0;
  }

  .stats-header {
    display: flex;
    align-items: baseline;
    justify-content: space-between;
    margin-bottom: var(--space-2);
  }

  .stats-actions {
    display: flex;
    gap: 0.15rem;
  }

  @media (pointer: coarse) {
    .stats-actions {
      gap: var(--space-2);
    }
  }

  .stats-grid {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: var(--space-2) var(--space-3);
    margin-bottom: var(--space-2);
  }

  .stat {
    display: flex;
    flex-direction: column;
  }

  .stat-value {
    font-size: var(--text-sm);
    font-weight: var(--weight-medium);
    color: var(--text-primary);
  }

  .stats-dates {
    display: flex;
    flex-direction: column;
    gap: 0.1rem;
  }

  .stats-loading,
  .stats-notes {
    font-size: var(--text-xs);
    color: var(--text-muted);
    font-style: italic;
    white-space: pre-wrap;
    padding: var(--space-1) 0;
    border-top: 1px solid var(--border-subtle);
  }
</style>
