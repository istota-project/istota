// The web server answers `/istota/google/connected` with this route's document
// (`webui/public_api.shell_response`), at that address with no slash, so the
// build writes `google/connected.html` with asset paths relative to it.
export const trailingSlash = 'never';
