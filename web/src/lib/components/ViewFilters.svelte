<script lang="ts" module>
  export type FilterView = 'all' | 'unread' | 'starred' | 'archived';
</script>

<script lang="ts" generics="V extends FilterView">
  import { Archive, Circle, Star } from '@lucide/svelte';
  import { SidebarNav } from '@minot/ui';

  interface Props {
    /** The view on screen, or null while a single item (a room, a feed) is.
     * Its type says which views the page has. */
    current: V | null;
    /** The URL each view lives at, so a view opens in a new tab too. */
    href: (view: V) => string;
    /** A plain click: apply the view in place rather than navigating. */
    onselect: (view: V) => void;
    unread?: number;
    starred?: number;
    /** The count on an Archived entry, drawn only when this is given: chat has
     * one and feeds has not. */
    archived?: number;
  }

  let { current, href, onselect, unread = 0, starred = 0, archived }: Props = $props();

  const views = $derived([
    { view: 'all', label: 'All' },
    { view: 'unread', label: 'Unread', icon: Circle, count: unread, countLabel: 'unread' },
    {
      view: 'starred',
      label: 'Starred',
      icon: Star,
      count: starred,
      countLabel: 'starred',
      countTone: 'muted' as const,
    },
    ...(archived === undefined
      ? []
      : [
          {
            view: 'archived',
            label: 'Archived',
            icon: Archive,
            count: archived,
            countLabel: 'archived',
            countTone: 'muted' as const,
          },
        ]),
  ]);
  const items = $derived(
    views.map((item) => ({
      ...item,
      href: href(item.view as V),
      active: current === item.view,
    })),
  );
</script>

<!-- The All / Unread / Starred block over chat's rooms and feeds' sources, so
     the two sidebars read the same. -->
<SidebarNav
  {items}
  label="Views"
  divider
  onnavigate={(item, event) => {
    if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey)
      return;
    event.preventDefault();
    onselect(item.view as V);
  }}
/>
