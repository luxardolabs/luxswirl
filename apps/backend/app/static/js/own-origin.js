/**
 * This server's own address, as the browser knows it (ES6 Module)
 *
 * A panel that shows an address to copy marks the place its server's address goes
 * with `data-own-origin`: behind a proxy only the browser knows that address.
 */

function fill(root) {
    root.querySelectorAll('[data-own-origin]').forEach((place) => {
        place.textContent = window.location.origin;
    });
}

export function init() {
    fill(document);
    document.body.addEventListener('htmx:afterSettle', (event) => fill(event.detail.target));
}
