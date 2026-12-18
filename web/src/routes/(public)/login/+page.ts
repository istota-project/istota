// The web server answers `/istota/login` with this route's document
// (`webui/public_api.shell_response`), at that address with no slash, so the
// build writes `login.html` with asset paths relative to it.
export const trailingSlash = 'never';
