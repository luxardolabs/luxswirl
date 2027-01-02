/**
 * Check Assertions - the rows of what a check asserts of its answer (ES6 Module)
 *
 * Each list is a fieldset holding its rows and the <template> of a new one. A row's
 * fields share their names with every other's, and are posted in order.
 */

// How many rows this page was given: each one's fields have ids of their own
let added = 0;

/**
 * A new row from the <template> of `list`, whose ids hold "-new-": a label names its
 * field by id, so each row takes its own
 */
function newRow(list) {
    const row = list.querySelector('template').content.cloneNode(true);
    added += 1;
    const own = (id) => id.replace('-new-', `-added-${added}-`);
    row.querySelectorAll('[id]').forEach((field) => { field.id = own(field.id); });
    row.querySelectorAll('label').forEach((label) => { label.htmlFor = own(label.htmlFor); });
    return row;
}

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
    rows.append(newRow(list));
    rows.lastElementChild.querySelector('select, textarea').focus();
}

/**
 * Show the value of a row whose operator compares with one. It stays posted, blank, where
 * it is not shown: a row posts one of each field
 */
function updateValue(operator) {
    const value = operator.closest('[data-assertion]').querySelector('[name="assertion_value"]');
    const compared = !['exists', 'not_empty'].includes(operator.value);
    const field = value.closest('[data-assertion-value]');
    field?.classList.toggle('max-sm:hidden', !compared);
    field?.classList.toggle('sm:invisible', !compared);
    value.required = compared;
    if (!compared) value.value = '';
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
    document.addEventListener('change', (e) => {
        if (e.target.matches('[name="assertion_op"]')) updateValue(e.target);
    });
}
