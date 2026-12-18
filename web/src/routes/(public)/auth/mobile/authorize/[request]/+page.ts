// The web server answers `/istota/auth/mobile/authorize/<id>` with this route's
// document (`webui/public_api.shell_response`) whatever the id, so it is
// prerendered once, as `auth/mobile/authorize/request.html`, with no slash and
// asset paths relative to an address of that depth. The page reads the id
// from its own address.
export const trailingSlash = 'never';

export function entries() {
  return [{ request: 'request' }];
}
