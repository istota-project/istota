// The probe's stand-in for the relic viewer: it frames the document and passes on what it reports.
// It answers messages from any frame, because the probe reports from nested ones too.
const params = document.documentElement.dataset;
function report(entry) {
  return fetch('/report', {
    method: 'POST',
    body: JSON.stringify({ mode: params.mode, case: params.case, ...entry }),
  });
}
document.addEventListener('securitypolicyviolation', (event) => {
  report({ vector: 'viewer-csp', detail: event.effectiveDirective + ' ' + event.blockedURI.slice(0, 120) });
});
addEventListener('message', (event) => {
  if (event.data && event.data.relicProbe) report({ ...event.data.relicProbe, origin: event.origin });
});
if (params.next) setTimeout(() => { location.href = params.next; }, Number(params.wait));
