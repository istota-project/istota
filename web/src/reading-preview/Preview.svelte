<script lang="ts">
  import { Button, Card, Checkbox } from '@minot/ui';
  import ReadingBody from '$lib/components/reading/ReadingBody.svelte';
  import ReadingOriginal from '$lib/components/reading/ReadingOriginal.svelte';
  import { toggleTheme } from '$lib/stores/theme';

  interface Letter {
    html: string;
    quoted_html: string;
    blocked_images: number;
  }

  const ADDRESS = '/istota/api/mock/reading';

  let pictures = $state(true);
  let larger = $state(false);

  async function letter(view: string): Promise<Letter> {
    const answer = await fetch(`${ADDRESS}/body?view=${view}&pictures=${pictures ? 1 : 0}`);
    if (!answer.ok) throw new Error(await answer.text());
    return answer.json();
  }

  // What Settings will put on the document root.
  $effect(() => {
    const style = document.documentElement.style;
    const wanted = { '--reading-size': '1.35', '--reading-font': 'var(--font-serif)' };
    for (const [name, value] of Object.entries(wanted)) {
      if (larger) style.setProperty(name, value);
      else style.removeProperty(name);
    }
  });
</script>

{#snippet shown(view: 'clean' | 'text', compact = false)}
  {#await letter(view)}
    <p class="text-caption">Loading…</p>
  {:then { html, quoted_html, blocked_images }}
    <ReadingBody
      {html}
      quoted={quoted_html}
      {view}
      {compact}
      blockedPictures={blocked_images > 0}
    />
  {:catch error}
    <p class="text-caption">{error.message}</p>
  {/await}
{/snippet}

<main>
  <div class="controls">
    <Button onclick={toggleTheme}>Light or dark</Button>
    <Checkbox bind:checked={pictures} label="Pictures" />
    <Checkbox bind:checked={larger} label="135 %, serif" />
  </div>
  <Card title="ReadingBody">{@render shown('clean')}</Card>
  <Card title="ReadingBody, text view">{@render shown('text')}</Card>
  <Card title="ReadingBody, compact">{@render shown('clean', true)}</Card>
  <Card title="ReadingOriginal">
    <ReadingOriginal
      src={`${ADDRESS}/original?pictures=${pictures ? 1 : 0}`}
      title="A newsletter"
    />
  </Card>
  <p class="text-caption">The end of the page, to see what moves it.</p>
</main>

<style>
  main {
    display: grid;
    gap: var(--space-4);
    max-width: 44rem;
    margin-inline: auto;
    padding: var(--space-4) var(--space-3);
  }
  main > :global(*) {
    min-width: 0;
  }
  .controls {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--space-4);
  }
</style>
