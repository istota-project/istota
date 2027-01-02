/** What the frame around a mail as it was sent may do: be read by this page,
 *  for its height, and open a link beside it. Never `allow-scripts`, which
 *  with same-origin would let a mail act as the app. The server sends the same
 *  list in the document's own policy (`reading/original.py`, `ORIGINAL_SANDBOX`);
 *  `tests/test_reading_original.py` holds the two equal. */
export const ORIGINAL_SANDBOX = 'allow-same-origin allow-popups allow-popups-to-escape-sandbox';

/** The height a document is measured at. A mail that fills its window reports
 *  the height it is given, so it is given little. */
export const MEASURE_AT = 150;

/** Above this the frame scrolls by itself. */
export const MAX_HEIGHT = 30_000;
