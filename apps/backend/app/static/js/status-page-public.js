/**
 * Public status page content behaviour.
 *
 * The content region polls itself; the fade-in animation belongs to first paint
 * only, so it is stripped from cards that arrive in a refresh swap. A group a
 * visitor opened or closed stays so: a refresh morphs the page in place, and the
 * `open` it brings (the group's default) is not applied to a group already there.
 */

function keepGroupsAsChosen() {
    window.Idiomorph.defaults.callbacks.beforeAttributeUpdated = (name, node) =>
        !(name === 'open' && node.matches('details[data-status-group]'));
}

export function init() {
    keepGroupsAsChosen();
    document.addEventListener('htmx:afterSwap', (event) => {
        if (event.detail.target.id !== 'status-content') return;
        event.detail.target.querySelectorAll('.animate-fade-in').forEach((card) => {
            card.classList.remove('animate-fade-in');
            card.classList.add('opacity-100');
        });
    });
}

init();
