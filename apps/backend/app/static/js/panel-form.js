/**
 * Setting up a form swapped into the slide-over panel (ES6 Module)
 *
 * Every panel is swapped into base.html's #panel-container, after the page's
 * modules ran, so what a form needs beyond delegated listeners (its tags drawn,
 * its fields wired) is done when it arrives.
 */

/**
 * Call `setUp(form)` for each element matching `selector` that a swap brings
 * into the panel, once each: htmx says one swap once per element it added.
 *
 * Once it has settled, not as it is swapped in: over a panel still open, htmx first
 * gives each new element the class and style of the old one with its id, then puts
 * its own back, which would undo what `setUp` had set.
 */
export function onPanelForm(selector, setUp) {
    const ready = new WeakSet();
    document.body.addEventListener('htmx:afterSettle', (event) => {
        const panel = event.detail.target;
        if (panel.id !== 'panel-container') return;
        const form = panel.querySelector(selector);
        if (!form || ready.has(form)) return;
        ready.add(form);
        setUp(form);
    });
}
