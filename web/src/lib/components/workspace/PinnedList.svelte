<script lang="ts">
  import { CategoryGroup, Icon, KebabMenu, ListRow, type KebabItem } from '@minot/ui';
  import { Folder, TriangleAlert } from '@lucide/svelte';
  import type { WorkspaceConfigFile, WorkspacePin, WorkspacePlace } from '$lib/api';
  import { viewer } from '$lib/fileViewer/store.svelte';
  import { fileIcon } from './filePresentation';
  import TaskReachIcon from './TaskReachIcon.svelte';
  import { placeForRef, reachesTasks, type TaskReachScope } from './reach';
  let {
    pins,
    places,
    botName,
    busy,
    onRemove,
    configFiles,
    onEdit,
    revealAction,
    href,
    onNavigate,
  }: {
    pins: WorkspacePin[];
    places: WorkspacePlace[];
    botName: string;
    busy: boolean;
    onRemove: (pin: WorkspacePin) => void;
    configFiles: WorkspaceConfigFile[];
    onEdit: (file: WorkspaceConfigFile) => void;
    revealAction: (
      ref: string | null | undefined,
      provider?: 'workspace' | 'drive',
      available?: boolean,
    ) => KebabItem;
    href: (place: string, path?: string) => string;
    onNavigate: (event: MouseEvent, place: string, path?: string) => void;
  } = $props();
  function actions(pin: WorkspacePin): KebabItem[] {
    const items: KebabItem[] = [];
    if (pin.provider === 'workspace' && pin.available && !pin.is_dir) {
      const file = configFiles.find((file) => file.editable && file.view_path === pin.ref);
      if (file) items.push({ label: 'Edit', onSelect: () => onEdit(file) });
    }
    items.push(revealAction(pin.ref, pin.provider, pin.available));
    items.push({ label: 'Remove pin', disabled: busy, onSelect: () => onRemove(pin) });
    return items;
  }
  // The place whose reach a pin shows, or null where the row has no link or button to carry the description.
  function pinScope(place: WorkspacePlace | null): TaskReachScope | undefined {
    if (place?.kind === 'room') return 'room';
    if (place?.kind === 'group') return 'group';
    return undefined;
  }

  function pinPlace(pin: WorkspacePin) {
    if (!pin.available) return null;
    if (pin.provider === 'drive') {
      return pin.web_url ? (places.find((place) => place.kind === 'drive') ?? null) : null;
    }
    return placeForRef(places, pin.ref);
  }
  function folderTarget(pin: WorkspacePin) {
    if (!pin.available || !pin.is_dir || pin.provider !== 'workspace') return null;
    const place = placeForRef(places, pin.ref);
    return place
      ? { place: place.id, path: pin.ref.slice(place.view_root!.length).replace(/^\//, '') }
      : null;
  }
  /** What opening a pin does. Nothing for one that is gone or has nowhere to open. */
  function target(pin: WorkspacePin) {
    if (!pin.available) return {};
    const folder = folderTarget(pin);
    if (folder)
      return {
        href: href(folder.place, folder.path),
        onclick: (event: MouseEvent) => onNavigate(event, folder.place, folder.path),
      };
    if (pin.provider === 'drive')
      return pin.web_url ? { href: pin.web_url, target: '_blank', rel: 'noopener noreferrer' } : {};
    return pin.is_dir ? {} : { onclick: () => viewer.openFile(pin.ref) };
  }
</script>

<section aria-label="Pinned files">
  <CategoryGroup
    label="Pinned"
    collapsible
    defaultOpen={false}
    storageKey="workspace:section:pinned"
  >
    {#each pins as pin (pin.id)}
      {@const pinned = pinPlace(pin)}
      {@const access = pinned?.reach.private ?? null}
      {@const reachId = `task-reach-pin-${pin.id}`}
      {@const opens = target(pin)}
      {@const inert = !('href' in opens) && !('onclick' in opens)}
      <ListRow
        class="pin-row"
        title={pin.name}
        aria-describedby={access && reachesTasks(access) ? reachId : undefined}
        {...opens}
      >
        {#snippet icon()}
          <span class="pin-icon" class:inert
            ><Icon icon={pin.is_dir ? Folder : fileIcon(pin.name, pin.mime_type)} size="sm" /></span
          >
        {/snippet}
        <span class:inert>{pin.name}</span>
        {#snippet mark()}
          {#if access}
            <TaskReachIcon {access} {botName} id={reachId} scope={pinScope(pinned)} />
          {:else if !pin.available}
            <span class="pin-warning" title="Unavailable"
              ><Icon icon={TriangleAlert} size="sm" label="Unavailable" /></span
            >
          {/if}
        {/snippet}
        {#snippet trailing()}
          <KebabMenu ariaLabel={`Actions for ${pin.name}`} items={actions(pin)} />
        {/snippet}
      </ListRow>
    {:else}
      <p class="caption">Pin a file or folder to keep it here.</p>
    {/each}
  </CategoryGroup>
</section>

<style>
  .pin-icon {
    display: inline-flex;
    color: var(--accent-amber);
  }
  .pin-warning {
    display: inline-flex;
    color: var(--status-warn-fg);
  }
  .inert {
    color: var(--text-dim);
  }
</style>
