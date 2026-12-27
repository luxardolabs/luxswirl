/**
 * Maintenance window form (ES6 Module)
 *
 * The fields of the kind not chosen are disabled as well as hidden, so none of them is
 * required or sent.
 */

import { onPanelForm } from './panel-form.js';

function showKind(form) {
    const chosen = form.querySelector('input[name="kind"]:checked');
    form.querySelectorAll('[data-window-kind]').forEach((fields) => {
        const shown = fields.dataset.windowKind === chosen?.value;
        fields.classList.toggle('hidden', !shown);
        fields.disabled = !shown;
    });
}

function showPublicText(form) {
    const announced = form.querySelector('input[name="show_on_status_pages"]').checked;
    form.querySelector('[data-window-public]').classList.toggle('hidden', !announced);
    form.querySelector('input[name="public_text"]').required = announced;
}

/** Show the choices of a list that hold what is typed; a ticked one stays in sight. */
function narrow(find) {
    const wanted = find.value.trim().toLowerCase();
    find.closest('[data-pick-list]').querySelectorAll('[data-pick]').forEach((choice) => {
        const kept = choice.textContent.toLowerCase().includes(wanted)
            || choice.querySelector('input').checked;
        choice.classList.toggle('hidden', !kept);
    });
}

function setUp(form) {
    showKind(form);
    showPublicText(form);
    form.addEventListener('change', (event) => {
        if (event.target.name === 'kind') showKind(form);
        if (event.target.name === 'show_on_status_pages') showPublicText(form);
    });
    form.addEventListener('input', (event) => {
        if (event.target.matches('[data-pick-find]')) narrow(event.target);
    });
    form.addEventListener('keydown', (event) => {
        // Enter in a field that only narrows a list saves nothing.
        if (event.key === 'Enter' && event.target.matches('[data-pick-find]')) {
            event.preventDefault();
        }
    });
}

export function init() {
    onPanelForm('#maintenance-window-form', setUp);
}
