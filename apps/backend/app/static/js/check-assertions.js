/**
 * Check Assertions - the rows of what a check asserts of its answer (ES6 Module)
 *
 * Each list is a fieldset holding its rows and the <template> of a new one. A row's
 * fields share their names with every other's, and are posted in order.
 */

/**
 * Add a row to the fieldset of `button`, up to as many as a check takes
 */
function addRow(button) {
    const list = button.closest('fieldset');
    const rows = list.querySelector('[data-assertion-rows]');
    if (rows.children.length >= 20) {
        window.showToast?.('A check takes at most 20 assertions', 'error');
        return;
    }
    rows.append(list.querySelector('template').content.cloneNode(true));
    rows.lastElementChild.querySelector('select, textarea').focus();
}

/**
 * Initialize the assertion rows
 */
export function init() {
    document.addEventListener('click', (e) => {
        const add = e.target.closest('[data-add-assertion]');
        if (add) addRow(add);
        e.target.closest('[data-remove-assertion]')?.closest('[data-assertion]').remove();
    });
}
