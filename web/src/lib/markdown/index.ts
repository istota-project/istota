/**
 * Markdown renderer for chat messages, built on markdown-it.
 *
 * Safe by construction: the parser runs with `html: false`, so any raw HTML in
 * the source is escaped rather than passed through. The only tags that reach
 * the DOM are the ones markdown-it emits itself (a fixed, known set), which is
 * why we can use `{@html}` on the output without a separate sanitizer pass.
 * Link hrefs are additionally restricted to an http/https/mailto/relative
 * allowlist via `validateLink`, and every link gets `target`/`rel` hardening.
 * Images are narrower still: only our own chat-files endpoint may draw one —
 * see the `image` rule below.
 *
 * Supports the full CommonMark grammar plus markdown-it's built-in GFM tables
 * and strikethrough: fenced/indented code, inline code, bold, italic, strike,
 * links, autolinks, headings, nested ordered/unordered lists, blockquotes,
 * tables, and paragraphs. GFM task lists come from the `task_list` rule below.
 *
 * Fenced code blocks are syntax-highlighted with highlight.js (the `lib/common`
 * build — ~37 common languages). highlight.js escapes the code body itself, so
 * the `<pre>`-prefixed string it returns is safe to pass through markdown-it's
 * `highlight` hook. The emitted token spans (`.hljs-*`) are styled by the
 * palette in `src/app.css`.
 */
import MarkdownIt from 'markdown-it';
import hljs from 'highlight.js/lib/common';
import { base } from '$app/paths';
import { findMentions, mentionMatcher, type MentionTarget } from '$lib/mentions';

/** Where a link goes, as a reader checks it: the host of a web URL, the
 *  address of a mailto, otherwise the href as written. */
function linkDestination(href: string): string {
  if (/^mailto:/i.test(href)) return href.slice('mailto:'.length);
  if (/^https?:\/\//i.test(href)) {
    try {
      return new URL(href).host;
    } catch {
      return href;
    }
  }
  return href;
}

// The one `src` prefix an <img> may be drawn from: our own authenticated
// chat-files endpoint. This restates the shape `chatFileUrl` builds (api.ts) and
// shares only `base` with it, so the two *can* drift — and the drift is silent,
// since a prefix that stops matching degrades every image to a link, which is
// also the deliberate behaviour for a foreign src. What holds them together is a
// test: `index.test.ts` renders `chatFileUrl(...)`'s own output and requires an
// <img>, so a change to either spelling goes red. Importing api.ts here instead
// would pull its whole graph into a module that is otherwise a leaf.
//
// Everything served through it is a file out
// of the caller's own workspace, and since ISSUE-431 the server decides from the
// file's own magic numbers whether those bytes may render on our origin at all
// (`image_sniff.py`) — so a non-raster behind this prefix comes back as an
// attachment and the <img> degrades to its alt text rather than to a document.
//
// `validateLink` cannot carry this rule: markdown-it shares it between links and
// images, and a *link* to this same endpoint is the shipped file-handover form
// (`chatFileUrl`), which must keep working.
export const CHAT_FILES_PREFIX = `${base}/api/chat/files?`;

const SAFE_URL = /^(https?:\/\/|mailto:|\/)/i;

// Matched against the item's source as written, so an escaped `\[x]` or an
// entity `&#91;x]` stays text: by the time the rule runs both are plain text.
const TASK_MARKER_SOURCE = /^\[([ xX])\]\s/;
const TASK_MARKER_TEXT = /^\[[ xX]\](?:[ \t]|$)/;

/**
 * Is this token inside an `<a>`? Walk left for an unmatched `link_open`.
 *
 * `token.level` will not answer it — an image inside emphasis is level 1 too —
 * and the inline token stream is flat, so there is no parent to ask.
 */
function insideLink(tokens: { type: string }[], idx: number): boolean {
  let closed = 0;
  for (let i = idx - 1; i >= 0; i--) {
    const { type } = tokens[i];
    if (type === 'link_close') closed++;
    else if (type === 'link_open') {
      if (closed === 0) return true;
      closed--;
    }
  }
  return false;
}

/** The ceiling on a hinted axis. Nothing the model draws is this large, and a
 * bound is what keeps the ratio below in a range six decimal places can carry. */
const MAX_DIMENSION = 20000;

function pixels(raw: string | null): number | null {
  if (!raw || !/^[0-9]+$/.test(raw)) return null;
  const value = Number(raw);
  return value >= 1 && value <= MAX_DIMENSION ? value : null;
}

/**
 * A `#w=<px>&h=<px>` hint on an admitted src, as `width` / `height` attributes.
 *
 * Without them the transcript reflows while it is being read: the stylesheet
 * gives an image no height until its bytes arrive, so each one is a zero-height
 * box that grows when it decodes and shoves the text after it down the page.
 * `width` + `height` alongside the stylesheet's `height: auto` hands the
 * browser the ratio at parse time, so the box is reserved before the fetch
 * starts — and because the cap is a width bound rather than a height one, the
 * reserved box is already capped and is the box the loaded image ends up in.
 *
 * The fragment carries the hint rather than a query parameter, for two
 * reasons. It is never sent to the server, so it cannot collide with the
 * `path` parameter `/chat/files` reads. And it does not fork the HTTP cache the
 * way `&w=` would — a link and an image to the same file stay one entry. It is
 * inert to everything that is not this rule, so the URL still works when a
 * message is mirrored to Talk or email, and an image written without one
 * renders exactly as it did before.
 *
 * Both axes or neither: one alone gives no ratio, which is the whole point.
 * What is emitted is the parsed number and never the source string, since this
 * is model-authored text landing in a `{@html}` sink.
 *
 * A `width` attribute is a presentational size, not merely a hint, so it makes
 * the used width SPECIFIED rather than `auto` — and CSS2.1 §10.4 only
 * re-derives the other axis for a replaced element whose width is `auto`. With
 * a plain `max-height` in the sheet the height would then clamp and the
 * width would not follow, stretching the picture: measured at x1.23 on an
 * ordinary 4:3 capture and x9.68 on a tall one, with a hint that was CORRECT.
 * That is why `.embed` (primitives.css) states the cap as a bound on width
 * derived from `--embed-ratio` below, leaving `height: auto` free to follow
 * the ratio, and
 * why `object-fit: contain` sits underneath as the guarantee: an image is
 * never distorted, whatever the model wrote or a later rule does to the box.
 */
function sizeAttrs(src: string): string {
  const hash = src.indexOf('#');
  if (hash < 0) return '';
  const params = new URLSearchParams(src.slice(hash + 1));
  const width = pixels(params.get('w'));
  const height = pixels(params.get('h'));
  if (!width || !height) return '';
  // `--embed-ratio` is what lets the stylesheet state the height cap as a
  // bound on WIDTH instead. Both numbers are already validated integers in
  // 1..MAX_DIMENSION, so the quotient is in 0.00005..20000 and six decimal
  // places can neither round it to zero nor produce anything but digits and a
  // dot — nothing here reaches the `{@html}` sink that was not computed from
  // the two integers above.
  const ratio = (width / height).toFixed(6);
  return ` width="${width}" height="${height}" style="--embed-ratio:${ratio}"`;
}

const commentCloseMemo = new WeakMap<object, { from: number; at: number }>();

/** The next `-->` at or after `from` in a parse state's source, or -1. Kept per
 *  state because every unclosed `<!--` would otherwise search to the end again:
 *  2,000 of them in 16 KB took a minute. */
function nextCommentClose(state: { src: string }, from: number): number {
  const memo = commentCloseMemo.get(state);
  if (memo && from >= memo.from && (memo.at < 0 || from <= memo.at)) return memo.at;
  const at = state.src.indexOf('-->', from);
  commentCloseMemo.set(state, { from, at });
  return at;
}

/**
 * HTML comments in a document (ISSUE-964), rendered as nothing.
 *
 * With `html: false` a comment is escaped and printed, so the authoring note
 * the GROUP.md and USER.md starters open with showed on every preview. These
 * rules consume a complete `<!-- … -->` and emit no token, so no source text
 * reaches the `{@html}` sink and every other tag is still escaped. Untrusted
 * documents hide them too, as other markdown viewers do; the editor shows them.
 *
 * Wherever a rule is unsure it declines and the comment shows as text, which is
 * the safe direction: no `-->`, text after the closing `-->`, a line outdented
 * past a list item (as `html_block` checks), or a comment across a blank line
 * that the block rule declined.
 */
function hideHtmlComments(md: MarkdownIt) {
  md.block.ruler.before(
    'html_block',
    'html_comment',
    (state, startLine, endLine, silent) => {
      if (state.sCount[startLine] - state.blkIndent >= 4) return false;
      const start = state.bMarks[startLine] + state.tShift[startLine];
      if (!state.src.startsWith('<!--', start)) return false;
      const close = nextCommentClose(state, start + 2);
      if (close < 0) return false;
      let line = startLine;
      while (line < endLine && state.eMarks[line] <= close) {
        line++;
        if (line < endLine && state.sCount[line] < state.blkIndent && !state.isEmpty(line)) {
          return false;
        }
      }
      if (line >= endLine) return false;
      if (state.src.slice(close + 3, state.eMarks[line]).trim()) return false;
      if (!silent) state.line = line + 1;
      return true;
    },
    { alt: ['paragraph', 'reference', 'blockquote'] },
  );

  md.inline.ruler.before('html_inline', 'html_comment', (state) => {
    if (!state.src.startsWith('<!--', state.pos)) return false;
    const close = nextCommentClose(state, state.pos + 2);
    if (close < 0 || close + 3 > state.posMax) return false;
    state.pos = close + 3;
    return true;
  });
}

/** Build each presentation with the same escaping, link and image rules. */
function createRenderer(opts: {
  breaks: boolean;
  imageAffordance: boolean;
  untrusted?: boolean;
  hideComments?: boolean;
  /** Draws a link reference definition, and the brackets of `<name@host>`, as the text they are. */
  verbatim?: boolean;
}) {
  const md = new MarkdownIt({
    html: false, // never emit raw HTML from source — safe-by-construction
    linkify: true, // auto-link bare URLs
    breaks: opts.breaks, // chat uses hard breaks; documents keep soft breaks
    typographer: false,
    // Syntax-highlight fenced blocks. Returning a full `<pre><code>…</code></pre>`
    // string tells markdown-it to use it verbatim (it won't re-wrap). The `hljs`
    // class on <code> activates the token palette; `language-<lang>` is kept for
    // parity with the un-highlighted path and CSS hooks.
    highlight(str, lang): string {
      const langClass = lang ? ` language-${md.utils.escapeHtml(lang)}` : '';
      if (lang && hljs.getLanguage(lang)) {
        try {
          const { value } = hljs.highlight(str, { language: lang, ignoreIllegals: true });
          return `<pre><code class="hljs${langClass}">${value}</code></pre>`;
        } catch {
          // Fall through to the escaped-plain path on any hljs failure.
        }
      }
      // Unknown / missing language: escape the body ourselves and still tag it
      // `hljs` so the block background/padding match highlighted blocks.
      return `<pre><code class="hljs${langClass}">${md.utils.escapeHtml(str)}</code></pre>`;
    },
  });

  // Disable linkify's fuzzy (schema-less) link detection. Without this, bare
  // tokens like `FILENAME.md` get auto-linked because `.md` is a real TLD
  // (Moldova) — chat text is full of `something.md` filenames that must stay
  // plain text. Bare URLs that carry an explicit http(s)://  scheme still linkify.
  md.linkify.set({ fuzzyLink: false, fuzzyEmail: false });

  // Restrict link + image hrefs to a safe scheme allowlist. markdown-it already
  // blocks javascript:/vbscript:/etc.; this tightens it to exactly what chat
  // content should ever produce.
  md.validateLink = (url: string): boolean => SAFE_URL.test(url.trim());

  // Open links in a new tab with noopener/noreferrer. We layer onto the default
  // renderer rather than replacing it so URL normalization/encoding still runs.
  const defaultLinkOpen =
    md.renderer.rules.link_open ??
    ((tokens, idx, options, _env, self) => self.renderToken(tokens, idx, options));

  md.renderer.rules.link_open = (tokens, idx, options, env, self) => {
    const token = tokens[idx];
    token.attrSet('target', '_blank');
    token.attrSet('rel', 'noopener noreferrer');
    return defaultLinkOpen(tokens, idx, options, env, self);
  };

  // Untrusted text (`renderUntrustedMarkdown`): a link whose visible text is not
  // its own target says where it goes, so `[https://bank.example](https://evil.example)`
  // cannot pass for the bank. An autolink's text is its target and gets nothing.
  md.renderer.rules.link_close = (tokens, idx, options, env, self) => {
    const close = self.renderToken(tokens, idx, options);
    if (!env?.untrusted) return close;
    let open = idx - 1;
    while (open >= 0 && tokens[open].type !== 'link_open') open--;
    if (open < 0) return close;
    const opener = tokens[open];
    if (opener.markup === 'linkify' || opener.markup === 'autolink') return close;
    const href = opener.attrGet('href') ?? '';
    const text = tokens
      .slice(open + 1, idx)
      .map((t) => t.content)
      .join('')
      .trim();
    const destination = linkDestination(href);
    if (!destination || text === href || text === destination) return close;
    return `${close} <span class="md-link-dest">(${md.utils.escapeHtml(destination)})</span>`;
  };

  /**
   * Images: draw one only for our own chat-files endpoint, and degrade the rest
   * to links.
   *
   * A `![](https://someone-elses-host/x.png)` in an assistant body renders inline
   * under markdown-it's default rule, which fetches from a host the model picked
   * out of a page it was reading, with the reader's IP and referer, before the
   * reader has agreed to anything. `FeedCard` draws remote images too, but a
   * subscription is consent and a model's page-read is not. So an unadmitted src
   * becomes an ordinary link — the URL stays visible and following it is the
   * reader's choice. Nothing is silently dropped.
   *
   * A src the shared `validateLink` already refused (`javascript:`, `data:`) never
   * reaches here at all: markdown-it abandons the image token and leaves the
   * source as literal text, which is the existing refusal and stays as it is.
   * `![alt]()` is the one exception — an *empty* destination is refused by
   * `validateLink` and still yields a token, with `src=''` (measured) — so it is
   * handled here rather than assumed away. It renders as its own alt text: there
   * is nothing to link to, and an `<a href="">` would navigate to a second copy
   * of the current page.
   *
   * `role="button"` / `tabindex="0"` are the affordance for the lightbox: the
   * output goes through `{@html}`, so there is no element to wrap in a real
   * `<button>` and no Svelte-side way to make one focusable. `Message.svelte`
   * delegates click and Enter/Space off them.
   *
   * An admitted image *inside a link* gets neither, and gets `md-image-linked`
   * instead. `[![](chat-files-url)](https://anywhere)` is a shape the model can
   * write, and with the plain affordance it is a navigation to a host the model
   * chose wearing a zoom-in cursor and a button role — a worse version of the
   * thing the degradation above exists to prevent, and an interactive element
   * nested in another one. Here the anchor is the control, with the `target`/`rel`
   * hardening and a visible URL, and the image is its content. A Stage 3 click
   * handler must skip an image with an `<a>` ancestor for the same reason.
   *
   * This is the only rule here that builds its own markup rather than layering
   * onto `renderToken`, so it is the only one that has to escape by hand. Every
   * `escapeHtml` call on the src is defence rather than the guard: markdown-it's
   * `normalizeLink` has already percent-encoded a `"` in the src by the time the
   * rule sees it (measured). Keep them anyway — the thing being escaped is
   * model-authored text landing in a `{@html}` sink, and that upstream property
   * is not ours to rely on. A test pinning the src half would be vacuous for that
   * reason and is deliberately not written; `alt` and `title` have one each,
   * since neither `renderInlineAsText` nor the raw attr escapes.
   */
  md.renderer.rules.image = (tokens, idx, options, env, self) => {
    const token = tokens[idx];
    const src = token.attrGet('src') ?? '';
    // markdown-it puts the alt text in the token's inline children, not the attr.
    const alt = self.renderInlineAsText(token.children ?? [], options, env).trim();
    // Carried through rather than dropped: the default rule emits every attr, so
    // discarding `title` would be a silent behaviour change for `![a](x "t")`.
    const title = token.attrGet('title');
    const titleAttr = title ? ` title="${md.utils.escapeHtml(title)}"` : '';
    const href = md.utils.escapeHtml(src);

    if (!src) return md.utils.escapeHtml(alt);

    // Untrusted text may point at any file in the reader's own workspace, so it
    // never draws one inline; the image is a link like any foreign src.
    if (!src.startsWith(CHAT_FILES_PREFIX) || env?.untrusted) {
      // The label falls back to the URL rather than to nothing: an empty alt would
      // render an anchor with no text, which is invisible and unreachable.
      const label = md.utils.escapeHtml(alt || src);
      return `<a href="${href}"${titleAttr} target="_blank" rel="noopener noreferrer">${label}</a>`;
    }

    // Forced non-empty: a broken image with an empty alt is a blank space with
    // nothing to say what was lost.
    const altAttr = md.utils.escapeHtml(alt || 'image');
    const linked = insideLink(tokens, idx);
    const cls = linked ? 'md-image embed md-image-linked' : 'md-image embed';
    const affordance = linked || !opts.imageAffordance ? '' : ' role="button" tabindex="0"';
    return (
      `<img class="${cls}" src="${href}" alt="${altAttr}"${titleAttr}${sizeAttrs(src)}` +
      ` loading="lazy" decoding="async"${affordance} />`
    );
  };

  /**
   * `@name` mentions, as their own token (ISSUE-578).
   *
   * Runs over `text` tokens only, so a literal `@` inside a code span, a fenced
   * block or a link's text is never a mention: those reach here as
   * `code_inline`, `fence` and text between `link_open` and `link_close`, and
   * the last is skipped by depth. Which names match is the caller's list
   * (`env.mentions`), never any `@word`; see `$lib/mentions`.
   *
   * After `text_join`, not straight after `inline`: before it an escape such as
   * `a\_@bob` is three tokens, and `@bob` at the start of its own token loses
   * the `_` that, as the reader sees it, sits right before the `@`.
   *
   * Its renderer escapes the matched text, which is the only thing from the
   * source that reaches the `{@html}` sink; the class names are fixed strings.
   */
  md.core.ruler.after('text_join', 'mention', (state) => {
    const targets: MentionTarget[] | undefined = state.env?.mentions;
    if (!targets || targets.length === 0) return;
    const matcher = mentionMatcher(targets);
    if (!matcher) return;
    for (const block of state.tokens) {
      if (block.type !== 'inline' || !block.children) continue;
      const out: typeof block.children = [];
      let linkDepth = 0;
      for (const tok of block.children) {
        if (tok.type === 'link_open') linkDepth++;
        else if (tok.type === 'link_close') linkDepth = Math.max(0, linkDepth - 1);
        const spans =
          tok.type === 'text' && linkDepth === 0 ? findMentions(tok.content, targets, matcher) : [];
        if (spans.length === 0) {
          out.push(tok);
          continue;
        }
        let at = 0;
        for (const span of spans) {
          if (span.start > at) {
            const text = new state.Token('text', '', 0);
            text.content = tok.content.slice(at, span.start);
            out.push(text);
          }
          const mention = new state.Token('mention', '', 0);
          mention.content = tok.content.slice(span.start, span.end);
          mention.meta = { self: !!span.target.self };
          out.push(mention);
          at = span.end;
        }
        if (at < tok.content.length) {
          const text = new state.Token('text', '', 0);
          text.content = tok.content.slice(at);
          out.push(text);
        }
      }
      block.children = out;
    }
  });

  md.renderer.rules.mention = (tokens, idx) => {
    const tok = tokens[idx];
    const cls = tok.meta?.self ? 'mention mention-self' : 'mention';
    return `<span class="${cls}">${md.utils.escapeHtml(tok.content)}</span>`;
  };

  /**
   * GitHub task lists (ISSUE-960): a list item whose first paragraph opens with
   * `[ ]`, `[x]` or `[X]` and whitespace gets a disabled checkbox in place of the
   * marker, and GitHub's class names on the item and its list.
   *
   * Read-only on purpose: the box reflects the source and nothing writes it
   * back. The checkbox is a fixed string from its own renderer, so `html: false`
   * still holds; no input the source wrote reaches the output.
   */
  md.core.ruler.after('mention', 'task_list', (state) => {
    const tokens = state.tokens;
    for (let i = 2; i < tokens.length; i++) {
      const inline = tokens[i];
      if (inline.type !== 'inline' || !inline.children) continue;
      if (tokens[i - 1].type !== 'paragraph_open' || tokens[i - 2].type !== 'list_item_open') {
        continue;
      }
      const source = TASK_MARKER_SOURCE.exec(inline.content);
      const first = inline.children[0];
      if (!source || !first || first.type !== 'text') continue;
      const marker = TASK_MARKER_TEXT.exec(first.content);
      if (!marker) continue;

      first.content = first.content.slice(marker[0].length);
      const box = new state.Token('task_checkbox', '', 0);
      box.meta = { checked: source[1] !== ' ' };
      inline.children.unshift(box);

      const item = tokens[i - 2];
      item.attrJoin('class', 'task-list-item');
      // The item's own list is the first token before it at a lower level.
      for (let j = i - 3; j >= 0; j--) {
        if (tokens[j].level < item.level) {
          const classes = (tokens[j].attrGet('class') ?? '').split(' ');
          if (!classes.includes('contains-task-list')) {
            tokens[j].attrJoin('class', 'contains-task-list');
          }
          break;
        }
      }
    }
  });

  md.renderer.rules.task_checkbox = (tokens, idx) =>
    tokens[idx].meta?.checked
      ? '<input class="task-list-item-checkbox" type="checkbox" checked disabled>'
      : '<input class="task-list-item-checkbox" type="checkbox" disabled>';

  if (opts.hideComments) hideHtmlComments(md);
  if (opts.verbatim) {
    md.block.ruler.disable('reference');
    md.inline.ruler.disable('autolink');
  }

  return {
    linkify: md.linkify,
    parse: (src: string, env: Record<string, unknown>) => md.parse(src, env),
    render: (
      src: string,
      mentions?: readonly MentionTarget[],
      parsedEnv: Record<string, unknown> = {},
    ): string => {
      if (!src) return '';
      const env = { ...parsedEnv, ...(opts.untrusted ? { untrusted: true } : { mentions }) };
      return md.render(src, env);
    },
  };
}

/** Render a chat message. `mentions` names who may be `@`-mentioned where it
 *  is shown; without it nothing is styled as a mention. */
const chatRenderer = createRenderer({ breaks: true, imageAffordance: true });
export const renderMarkdown = chatRenderer.render;

const SCHEMED_URL = /^(https?:\/\/|mailto:)/i;

/** The links in plain text, found by the renderers' linkify: http, https or
 *  mailto, the scheme written out. Stricter than `SAFE_URL`, whose relative
 *  branch would let linkify's `//host` matches through. `[start, end)` index
 *  into `text`. */
export function findLinks(text: string): { start: number; end: number; url: string }[] {
  const matches = chatRenderer.linkify.match(text) ?? [];
  return matches
    .filter((m) => SCHEMED_URL.test(m.url))
    .map((m) => ({ start: m.index, end: m.lastIndex, url: m.url }));
}

/** Render a document without chat's hard line breaks or image controls. */
export const renderDocument = createRenderer({
  breaks: false,
  imageAffordance: false,
  hideComments: true,
}).render;

/** A document somebody else may have written, such as a file shared in Nextcloud. */
export const renderUntrustedDocument = createRenderer({
  breaks: false,
  imageAffordance: false,
  untrusted: true,
  hideComments: true,
}).render;

const renderUntrusted = createRenderer({
  breaks: true,
  imageAffordance: false,
  untrusted: true,
}).render;

/** Render text somebody outside the room wrote, such as a mail body. No
 *  mentions, no inline images, and every labelled link names its destination. */
export function renderUntrustedMarkdown(src: string): string {
  return renderUntrusted(src);
}

const renderNoticeText = createRenderer({
  breaks: true,
  imageAffordance: false,
  untrusted: true,
  verbatim: true,
}).render;

/** Render the text of a notification: `renderUntrustedMarkdown`, with nothing
 *  left out. A link reference definition draws nothing, so in a text somebody
 *  approves it could hide a line. */
export function renderNotice(src: string): string {
  return renderNoticeText(src);
}

/** Keep whole source ranges so omitted links never enter the preview DOM. */
export function renderMarkdownPreview(src: string): { html: string; truncated: boolean } {
  const normalized = src.replace(/\r\n?/g, '\n');
  const lines = normalized.split('\n');
  const env = {};
  const tokens = chatRenderer.parse(normalized, env);
  const selected: string[] = [];
  let truncated = false;
  for (let index = 0; index < tokens.length; index++) {
    const token = tokens[index];
    if (token.level !== 0 || !token.map || token.nesting === -1) continue;
    if (selected.length === 3) {
      truncated = true;
      break;
    }
    const start = token.map[0];
    let end = token.map[1];
    if (token.type === 'bullet_list_open' || token.type === 'ordered_list_open') {
      let items = 0;
      for (let at = index + 1; at < tokens.length && tokens[at].level > 0; at++) {
        const item = tokens[at];
        if (item.level !== 1 || item.type !== 'list_item_open' || !item.map) continue;
        items++;
        if (items === 5) end = item.map[1];
      }
      if (items > 5) truncated = true;
      else end = token.map[1];
    }
    selected.push(lines.slice(start, end).join('\n'));
  }
  // Reference definitions can live after an omitted block; retain the parser's
  // resolved references while rendering only the selected source ranges.
  return { html: renderMarkdown(selected.join('\n\n'), undefined, env), truncated };
}
