// luxarch:htmx-error-swap asset v3 - DO NOT edit this marker line; it is how repo.emitted_assets_current knows your copy is current. Re-emit with `luxarch --emit htmx-error-swap`.
// Canonical fleet HTMX error swap — emitted by `luxarch --emit htmx-error-swap`.
//
// Fleet ruling (`luxarch --playbook htmx-error-ux`): an unexpected error propagates
// to the global exception handler (`luxarch --emit exception-handler`), which returns status 500 with
// an HTML error PARTIAL and the header `HX-Error-Swap: true` when the request was an HX-Request.
//
// HTMX 2 does NOT swap non-2xx responses by default — it fires `htmx:responseError` and swaps nothing —
// so without this listener the user presses the button and the page does not change at all. This swaps
// the 500 body into the failing target, but ONLY for responses carrying the marker header, so a raw 500
// or a DEBUG stack trace (or any un-negotiated 5xx) is never injected into the page.
//
// A request that asked for no swap (`hx-swap="none"`, inherited, or `HX-Reswap: none`) has its own
// element as its target: a hidden form, a button. Its content is left alone, and the card is shown in
// the page's error region instead: the element with id `htmx-error-region` (place one in the base
// layout, styled as a fixed notice; when the page has none, one is appended to the body). The element
// that made the request also receives the event `htmx-error-swap:unswapped` (bubbling; detail: `xhr`,
// `html`, `region`), for an app that shows the error its own way.
//
// Load it once, globally (e.g. in your base layout's JS bundle).
(function () {
  "use strict";

  function firstWord(spec) {
    return String(spec || "").trim().split(/\s+/)[0];
  }

  // The swap style the request resolved to: the response's HX-Reswap, else the nearest hx-swap
  // (HTMX inherits it from an ancestor), else HTMX's default.
  function swapStyle(xhr, elt) {
    var reswap = xhr.getResponseHeader("HX-Reswap");
    if (reswap) {
      return firstWord(reswap);
    }
    var holder = elt && elt.closest ? elt.closest("[hx-swap],[data-hx-swap]") : null;
    if (holder) {
      return firstWord(holder.getAttribute("hx-swap") || holder.getAttribute("data-hx-swap"));
    }
    var config = window.htmx && window.htmx.config;
    return firstWord((config && config.defaultSwapStyle) || "innerHTML");
  }

  function errorRegion() {
    var region = document.getElementById("htmx-error-region");
    if (!region) {
      region = document.createElement("div");
      region.id = "htmx-error-region";
      region.setAttribute("role", "alert");
      document.body.appendChild(region);
    }
    return region;
  }

  document.body.addEventListener("htmx:responseError", function (evt) {
    var xhr = evt.detail && evt.detail.xhr;
    var target = evt.detail && evt.detail.target;
    var elt = (evt.detail && evt.detail.elt) || target;
    if (!(xhr && target && xhr.getResponseHeader("HX-Error-Swap") === "true")) {
      return;
    }
    if (swapStyle(xhr, elt) !== "none") {
      target.innerHTML = xhr.response;
      return;
    }
    var region = errorRegion();
    region.innerHTML = xhr.response;
    region.hidden = false;
    elt.dispatchEvent(
      new CustomEvent("htmx-error-swap:unswapped", {
        bubbles: true,
        detail: { xhr: xhr, html: xhr.response, region: region },
      })
    );
  });
})();
