import { describe, expect, it } from 'vitest';
import { isPicturePost, postTitle, titleRepeatsBody, titleStandsForBody } from './title';

describe('postTitle', () => {
  it('drops a file name standing in for a title on a picture', () => {
    expect(postTitle({ title: 'image.png', images: ['/a.png'], content: '' })).toBe('');
    expect(postTitle({ title: 'image.png', images: [], content: '' })).toBe('image.png');
    expect(postTitle({ title: 'Poster by me', images: ['/a.png'], content: '' })).toBe(
      'Poster by me',
    );
  });
});

describe('titleRepeatsBody', () => {
  it.each([
    ['Oak. The book of furniture. 1910.', 'Oak. The book of furniture. 1910. Internet Archive'],
    ['A tree on a rocky shore. 1855….', 'A tree on a rocky shore. 1855. Drawn by somebody.'],
    ['nemfrog: Fig. 129. Holiday placard....', 'nemfrog : Fig. 129. Holiday placard. 1916.'],
    ['Rosette patterns for turning.', 'nemfrog : Rosette patterns for turning. 1816'],
  ])('sees %j in %j', (title, body) => {
    expect(titleRepeatsBody(title, body)).toBe(true);
  });

  it.each([
    ['Paul Ford', 'Paul Ford wrote this in 2016 and has regretted nothing since.'],
    ['Clint Eastwood Dies at 96', 'Chris Kornelis, writing for The Wall Street Journal'],
    ['A title with no body', ''],
    ['…', 'Anything'],
  ])('keeps %j over %j', (title, body) => {
    expect(titleRepeatsBody(title, body)).toBe(false);
  });
});

const post = (content: string, images = ['/a.jpg']) => ({ title: '', images, content });

it('tells a captioned picture from an article that has one', () => {
  expect(isPicturePost(post('<p>Oak. 1910.</p>'))).toBe(true);
  expect(isPicturePost(post(`<p>${'Long story. '.repeat(60)}</p>`))).toBe(false);
  expect(isPicturePost(post('<p>Oak. 1910.</p>', []))).toBe(false);
});

it('lets the title stand for a caption, not for an article that opens with it', () => {
  const title = 'The harbour in winter: part two';
  const story = '<p>Long story. '.repeat(60);
  const standsFor = (own: string, content: string) =>
    titleStandsForBody({ ...post(content), title: own });
  expect(standsFor(title, `<p>${title}</p>`)).toBe(true);
  expect(standsFor('The harbour in…', `<p>${title}</p>${story}`)).toBe(true);
  expect(standsFor(title, `<h1>${title}</h1>${story}`)).toBe(false);
  expect(standsFor(title, story)).toBe(false);
});
