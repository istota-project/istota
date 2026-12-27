/** What a post's title is worth showing, given the rest of the post. */
import type { FeedEntry } from '$lib/api';

type TitledPost = Pick<FeedEntry, 'title' | 'images' | 'content'>;

const IMAGE_FILE_NAME = /\.(jpe?g|png|gif|webp|avif|heic|tiff?|bmp)$/i;

/** A picture saved to Are.na with no title is named after its file, and
 *  `image.png` under a picture says nothing. */
export function postTitle(entry: TitledPost): string {
  const title = (entry.title ?? '').trim();
  return entry.images.length > 0 && IMAGE_FILE_NAME.test(title) ? '' : title;
}

export function bodyText(html: string): string {
  if (!html) return '';
  // An inert document: nothing in it loads or runs.
  const text = new DOMParser().parseFromString(html, 'text/html').body.textContent ?? '';
  return text.replace(/\s+/g, ' ').trim();
}

const squash = (text: string) => text.replace(/\s+/g, '').toLowerCase();

/** Room for the name a reblog puts in front of the caption it repeats. */
const LEAD_IN = 40;
/** A shorter title that merely starts the first sentence is still a title. */
const MIN_REPEAT = 20;

// Tumblr's cut can land on a full stop: "Leben. 1855….".
const ELLIPSIS = /(\.{3,}|\.*…\.*)$/;

/** Tumblr and other caption-only sources cut the title out of the body's first
 *  line, so drawing both says the same thing twice. */
export function titleRepeatsBody(title: string, body: string): boolean {
  const cut = ELLIPSIS.test(title);
  const head = squash(title.replace(ELLIPSIS, ''));
  const text = squash(body);
  if (!head || !text) return false;
  if (head === text) return true;
  if (!cut && head.length < MIN_REPEAT) return false;
  const at = text.indexOf(head);
  return at >= 0 && at <= LEAD_IN;
}

/** Above this a post with a picture is an article that has one. */
const CAPTION_MAX = 320;

/** A post that is its pictures, with at most a caption. */
export function isPicturePost(entry: TitledPost): boolean {
  return entry.images.length > 0 && bodyText(entry.content).length <= CAPTION_MAX;
}

/** Whether the title says enough of a post whose body repeats it: it was cut
 *  out of a caption. An article that opens with its title has more to show. */
export function titleStandsForBody(entry: TitledPost): boolean {
  const title = postTitle(entry);
  return (
    titleRepeatsBody(title, bodyText(entry.content)) &&
    (ELLIPSIS.test(title) || isPicturePost(entry))
  );
}
