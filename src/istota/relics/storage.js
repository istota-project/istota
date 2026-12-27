// The first script in every relic. A page with no origin of its own has no
// storage, so this stands in for it: reads come from a copy the server filled,
// and each write is also posted to the viewer, which saves it. It hands links
// to the viewer as well, since the frame can open nothing. And it sends a form's
// `submit` event, which a browser does not where the sandbox allows no forms.
//
// Someone the relic was shared with keeps what they enter in their own browser.
// The server has none of it, so `saved` is null and the viewer leaves the pairs
// in the frame's name, which is there before any script runs.
//
// `document.compose` calls this function. Never write a closing script tag or
// an HTML comment opener in here.
(function (saved, maxBytes, maxKeys) {
  "use strict";
  const viewer = window.parent;
  if (saved === null) {
    try {
      saved = JSON.parse(window.name || "[]");
    } catch {
      saved = [];
    }
    window.name = "";
  }
  const encoder = new TextEncoder();
  const cost = (key, value) => encoder.encode(key).length + encoder.encode(value).length;
  // The target is the page around the frame, which `frame-ancestors` holds to
  // this install. Its origin cannot be read from here.
  const post = (message) => viewer.postMessage(message, "*");

  function makeStorage(entries, report) {
    const items = new Map(entries);
    let used = 0;
    items.forEach((value, key) => { used += cost(key, value); });

    const methods = {
      get length() { return items.size; },
      key(index) {
        const keys = [...items.keys()];
        return index in keys ? keys[index] : null;
      },
      getItem(key) {
        key = String(key);
        return items.has(key) ? items.get(key) : null;
      },
      setItem(key, value) {
        key = String(key);
        value = String(value);
        const isNew = !items.has(key);
        const after = used + cost(key, value) - (isNew ? 0 : cost(key, items.get(key)));
        if (after > maxBytes || (isNew && items.size >= maxKeys)) {
          throw new DOMException("There is no room left to save this.", "QuotaExceededError");
        }
        items.set(key, value);
        used = after;
        report({ type: "set", key, value });
      },
      removeItem(key) {
        key = String(key);
        if (!items.has(key)) return;
        used -= cost(key, items.get(key));
        items.delete(key);
        report({ type: "remove", key });
      },
      clear() {
        items.clear();
        used = 0;
        report({ type: "clear" });
      },
    };

    // So that `localStorage.name` and `Object.keys(localStorage)` work too.
    const isItem = (name) => typeof name === "string" && !(name in methods) && items.has(name);
    return new Proxy(Object.create(methods), {
      get: (target, name) => (isItem(name) ? items.get(name) : target[name]),
      has: (target, name) => isItem(name) || name in target,
      set(target, name, value) {
        if (typeof name === "string" && !(name in methods)) methods.setItem(name, value);
        return true;
      },
      deleteProperty(target, name) {
        if (isItem(name)) methods.removeItem(name);
        return true;
      },
      ownKeys: () => [...items.keys()],
      getOwnPropertyDescriptor: (target, name) => (items.has(name)
        ? { value: items.get(name), writable: true, enumerable: true, configurable: true }
        : undefined),
    });
  }

  const define = (name, storage) => {
    Object.defineProperty(window, name, { value: storage, configurable: true, enumerable: true });
  };
  define("localStorage", makeStorage(saved, post));
  define("sessionStorage", makeStorage([], () => {}));

  window.addEventListener("click", (event) => {
    if (event.defaultPrevented) return;
    const link = event.composedPath().find((node) => /^(a|area)$/i.test(node.tagName) && node.href);
    if (!link) return;
    let url;
    try {
      // In an SVG `href` is an object.
      url = new URL(typeof link.href === "string" ? link.href : link.href.baseVal, location.href);
    } catch {
      return;
    }
    if (url.href.split("#")[0] === location.href.split("#")[0]) {
      // A link to a place in the page scrolls. Loading the page again is refused.
      if (!url.href.includes("#")) event.preventDefault();
      return;
    }
    if (!["http:", "https:", "mailto:"].includes(url.protocol)) return;
    event.preventDefault();
    post({ type: "open", url: url.href });
  });

  // What a browser does up to the point of sending a form. Nothing is sent.
  function submit(form, button) {
    if (!form.noValidate && !button?.formNoValidate && !form.reportValidity()) return;
    const event = new SubmitEvent("submit", { bubbles: true, cancelable: true, submitter: button });
    if (form.dispatchEvent(event) && (button?.formMethod || form.method) === "dialog") {
      form.closest("dialog")?.close(button?.value);
    }
  }
  const submits = (node) => /^(submit|image)$/.test(node.type) && node.form;

  // Enter in a field arrives here too, as a click on the form's button.
  window.addEventListener("click", (event) => {
    const button = event.defaultPrevented ? null : event.composedPath().find(submits);
    if (!button) return;
    event.preventDefault();
    submit(button.form, button);
  });
  window.addEventListener("keydown", (event) => {
    const field = event.composedPath()[0];
    if (event.key !== "Enter" || event.defaultPrevented || event.isComposing) return;
    if (field.tagName !== "INPUT" || !field.form || /^(button|reset|file|color)$/.test(field.type)) return;
    if (![...field.form.elements].some(submits)) submit(field.form, null);
  });
  if (window.HTMLFormElement) {
    HTMLFormElement.prototype.requestSubmit = function (button) { submit(this, button ?? null); };
  }

  // The viewer makes the frame shorter for the iOS app's keyboard, and WebKit
  // leaves the field being typed in below the new edge.
  window.addEventListener("resize", () => {
    const field = document.activeElement;
    if (field?.matches("input, textarea, select, [contenteditable]")) field.scrollIntoView({ block: "nearest" });
  });

  document.currentScript.remove();
})
