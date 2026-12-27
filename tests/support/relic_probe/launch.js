// The home-screen case: say how the page was let in, and take the key out of the address.
history.replaceState(null, '', location.pathname);
const standalone = navigator.standalone === true || matchMedia('(display-mode: standalone)').matches;
document.getElementById('how').textContent += (standalone ? ', standalone' : ', in the browser') + ', address ' + location.pathname + location.search;
fetch('/report', {
  method: 'POST',
  body: JSON.stringify({ mode: 'p', case: 'launch', vector: 'launch', ok: standalone, detail: document.documentElement.dataset.how }),
});
