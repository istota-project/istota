<script lang="ts">
  import { tick } from 'svelte';
  import { Icon } from '@minot/ui';
  import { ChevronRight, ChevronDown, X } from '@lucide/svelte';
  import type { Segment, ToolEntry } from '$lib/stores/segments';

  // The model's tool calls for one assistant turn, in order, with the user's
  // `!steer` notes where the model got them. Rendered as ONE chip — collapsed
  // shows the active action; expanded lists every call and note. The
  // model's reasoning and narration are NOT shown (the actions are descriptive
  // enough); the final answer streams prominent outside this component.
  let { steps, streaming = false }: { steps: Segment[]; streaming?: boolean } = $props();

  let expanded = $state(false);
  let root = $state<HTMLElement>();

  type ToolStep = Extract<Segment, { kind: 'tool' }>;
  type NoteStep = Extract<Segment, { kind: 'steer' }>;
  const rows = $derived(
    steps.filter((s): s is ToolStep | NoteStep => s.kind === 'tool' || s.kind === 'steer'),
  );
  const tools = $derived(rows.filter((s): s is ToolStep => s.kind === 'tool'));
  // The chip's line when it holds notes and no call.
  const lastNote = $derived(rows.findLast((s): s is NoteStep => s.kind === 'steer'));
  const toolCount = $derived(tools.length);
  // The active action: the running tool, else the most recent one.
  const activeTool = $derived(
    [...tools].reverse().find((t) => t.tool.running)?.tool ?? tools[tools.length - 1]?.tool ?? null,
  );
  // Busy follows the `streaming` prop alone — the parent (Message.svelte)
  // already scopes it to just the trailing activity group of a live message
  // (`gi === lastActivityIdx`), which is the only in-progress work phase. We
  // deliberately do NOT key off per-tool `running` flags: the default
  // ClaudeCodeBrain never emits `tool_end`, so every tool stays `running` until
  // the terminal event — keying on that would make every earlier chip animate.
  const busy = $derived(streaming);

  // Which rows read as in progress. The `running` flags are only believed once
  // some call has ended: until then nothing says this brain reports ends at all,
  // and the latest call is the one that is going.
  const activeIds = $derived.by(() => {
    if (!busy) return new Set<string>();
    const running = tools.filter((t) => t.tool.running);
    if (running.length > 0 && running.length < tools.length) {
      return new Set(running.map((t) => t.id));
    }
    return new Set(tools.slice(-1).map((t) => t.id));
  });

  // Descriptions open with the tool's emoji. In the list it goes in the gutter,
  // so a wrapped description hangs clear of it.
  const LEADING_EMOJI =
    /^(\p{Extended_Pictographic}(?:\uFE0F|\u200D\p{Extended_Pictographic})*)\s+/u;
  const NOTE_GLYPH = '↪️';
  const noteText = (note: NoteStep) => `Your note: ${note.text}`;
  function rowParts(tool: ToolEntry): { glyph: string; text: string } {
    const label = tool.description || tool.name;
    const glyph = label.match(LEADING_EMOJI);
    return glyph
      ? { glyph: glyph[1], text: label.slice(glyph[0].length) }
      : { glyph: '', text: label };
  }

  async function toggle() {
    expanded = !expanded;
    if (expanded) return;
    // Collapsed from the pinned header of a long list, the chip itself is above
    // the fold.
    await tick();
    root?.scrollIntoView?.({ block: 'nearest' });
  }

  // One phase for every sweep on the page, so the highlight does not start over
  // each time the next action takes it, or when the chip is opened.
  function inPhase(el: HTMLElement) {
    for (const animation of el.getAnimations?.() ?? []) animation.startTime = 0;
  }
</script>

<div class="activity" class:open={expanded} bind:this={root}>
  <button class="head" onclick={toggle} type="button" aria-expanded={expanded}>
    {#if busy && !expanded}<span class="sweep" aria-hidden="true" {@attach inPhase}></span>{/if}
    <span class="chev">
      {#if expanded}<Icon icon={ChevronDown} size="sm" />{:else}<Icon
          icon={ChevronRight}
          size="sm"
        />{/if}
    </span>
    <!-- Collapsed: the active action. Expanded: a static label only — every
		     call is listed in the chain below, so repeating the latest here would
		     duplicate the last row. -->
    <span class="current">
      {#if expanded}
        <span class="msg label">{busy ? 'Working…' : 'Activity'}</span>
      {:else if activeTool}
        <span class="action">
          {#if activeTool.success === false}
            <span class="status"><Icon icon={X} size="xs" /></span>
          {/if}
          <span class="desc">{activeTool.description || activeTool.name}</span>
        </span>
      {:else if lastNote}
        <span class="action"><span class="desc">{NOTE_GLYPH} {noteText(lastNote)}</span></span>
      {:else}
        <span class="msg">Working…</span>
      {/if}
    </span>
    {#if toolCount > 0}<span class="count">{toolCount}</span>{/if}
  </button>

  {#if expanded}
    <!-- Expanded: every tool call and note in order, each in full. -->
    <ol class="chain">
      {#each rows as step (step.id)}
        {@const active = activeIds.has(step.id)}
        {@const failed = step.kind === 'tool' && step.tool.success === false}
        {@const parts =
          step.kind === 'tool' ? rowParts(step.tool) : { glyph: NOTE_GLYPH, text: noteText(step) }}
        <li class="row" class:active class:failed aria-current={active ? 'step' : undefined}>
          {#if active}<span class="sweep" aria-hidden="true" {@attach inPhase}></span>{/if}
          <span class="gutter">
            {#if failed}
              <Icon icon={X} size="xs" /><span class="visually-hidden">Failed:</span>
            {:else}
              {parts.glyph}
            {/if}
          </span>
          <span class="full">{parts.text}</span>
        </li>
      {/each}
    </ol>
  {/if}
</div>

<style>
  .activity {
    /* Vertical spacing is owned by Message's `.chip-slot` (neighbour-aware);
		   keep this margin 0 so a tool-first chip sits flush under the meta. */
    margin: 0;
    border-radius: var(--radius-sm);
    background: var(--surface-reading-card);
    /* The turn's content width, so a long action or the open list ends where
		   the answer beside it does. */
    max-width: min(100%, var(--chat-body-max));
    width: fit-content;
    min-width: 0;
  }
  .activity.open {
    width: 100%;
  }

  /* The live highlight. A strip moved by transform inside one line of the chip
	   (the header, or the active row), never a background on the chip itself: that
	   repaints the whole list every frame and stretches with its height. It leaves
	   the box at both ends, so the loop has no seam. */
  .sweep {
    position: absolute;
    inset: 0 auto 0 0;
    width: 60%;
    z-index: -1;
    pointer-events: none;
    background: linear-gradient(90deg, transparent, var(--shimmer-tint), transparent);
    transform: translateX(-100%);
    animation: activity-sweep 2.4s ease-in-out infinite;
  }
  @keyframes activity-sweep {
    to {
      transform: translateX(167%);
    }
  }
  @media (prefers-reduced-motion: reduce) {
    .sweep {
      display: none;
    }
  }

  .head {
    position: relative;
    isolation: isolate;
    overflow: clip;
    display: flex;
    align-items: center;
    gap: var(--space-2);
    width: 100%;
    background: none;
    border: none;
    border-radius: inherit;
    color: var(--text-muted);
    font: inherit;
    font-size: var(--text-xs);
    padding: var(--space-1) var(--space-2);
    cursor: pointer;
    text-align: left;
    min-width: 0;
  }
  .head:hover {
    color: var(--text-secondary);
  }
  /* A long list keeps its header, and the way to close it, in view. */
  .open .head {
    position: sticky;
    /* The transcript scroller's top padding, which a sticky box stops short of. */
    top: calc(-1 * var(--space-2));
    z-index: 1;
    background: var(--surface-reading-card);
    border-bottom: 1px solid var(--border-default);
    border-radius: var(--radius-sm) var(--radius-sm) 0 0;
  }

  .chev {
    display: inline-flex;
    align-items: center;
    flex: 0 0 auto;
    opacity: 0.6;
  }

  /* Current step: the active action (or a quiet label when expanded). */
  .current {
    flex: 1;
    min-width: 0;
    display: flex;
    flex-direction: column;
    gap: 0.15rem;
    overflow: hidden;
  }
  .msg {
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    font-style: italic;
    color: var(--text-dim);
  }
  /* Expanded-header label: a quiet stand-in for the live action (which moves
	   into the chain below when expanded). */
  .msg.label {
    font-style: normal;
  }
  .action {
    min-width: 0;
    display: flex;
    align-items: center;
    gap: var(--space-1);
    overflow: hidden;
  }
  .desc {
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    font-family: var(--font-mono);
    color: var(--text-secondary);
  }
  .status {
    display: inline-flex;
    align-items: center;
    flex: 0 0 auto;
  }
  .count {
    flex: 0 0 auto;
    font-variant-numeric: tabular-nums;
    background: var(--surface-base);
    border-radius: var(--radius-pill);
    padding: 0 var(--space-2);
    font-size: var(--text-xs);
    opacity: 0.8;
  }

  .chain {
    list-style: none;
    margin: 0;
    padding: var(--space-1) 0;
    font-size: var(--text-xs);
    line-height: var(--leading-snug);
  }
  /* The gutter is the header's chevron column, so descriptions line up under
	   the header's label. */
  .row {
    position: relative;
    isolation: isolate;
    overflow: clip;
    display: grid;
    grid-template-columns: var(--icon-sm) minmax(0, 1fr);
    column-gap: var(--space-2);
    padding: 0.15rem var(--space-2);
    color: var(--text-muted);
  }
  .gutter {
    height: 1lh;
    display: flex;
    align-items: center;
    justify-content: center;
    white-space: nowrap;
    opacity: 0.6;
  }
  .full {
    font-family: var(--font-mono);
    overflow-wrap: anywhere;
  }
  .row.failed .gutter {
    color: var(--status-danger-fg);
    opacity: 1;
  }
  /* The running call sits in the list as a chip of its own, inset by the list's
	   own padding on every side. The margin comes out of the row's padding, so its
	   text stays in column. */
  .row.active {
    margin-inline: var(--space-1);
    padding: var(--space-1);
    border-radius: var(--radius-sm);
    background: var(--surface-base);
    color: var(--text-primary);
  }
  .row.active:not(:first-child) {
    margin-top: var(--space-1);
  }
  .row.active .gutter {
    opacity: 1;
  }
</style>
