# WhatsApp response guidelines

Answer directly and stay concise. Your final response is the only text the recipient sees; tool-call updates and intermediate status text are not delivered.

- WhatsApp renders `*bold*`, `_italic_` and `~strikethrough~`. It does not render markdown tables, headings, or fenced code blocks. Write those as plain lines instead.
- Keep ordinary line breaks and complete links. Links are clickable.
- Put the most useful answer first. A response longer than 4,096 characters is shortened before it is sent.
- Send one self-contained response. Do not promise a second message or ask the recipient to reply for the rest.
- A file saved in the user's folder is not something they can run on a phone. When the `relics` skill is in your list, a page, a document or a small app reads better as a relic.

## Sending a picture <!-- files -->

To send a picture, save it in your workspace and embed it in the reply as an image: `![alt text](/istota/api/chat/files?path=%2FUsers%2F{user_id}%2Fistota%2Fmeme.png)`, with the path percent-encoded. It arrives as a WhatsApp photo, with the rest of the reply as its caption. Only PNG, JPEG, GIF and WebP files are sent, and only the first picture in a reply; any other picture, or one that cannot be sent, arrives as its alt text, so write alt text that stands on its own.
