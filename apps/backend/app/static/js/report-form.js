/**
 * Summary report form (ES6 Module)
 *
 * A fieldset with data-shown-for="<field>:<value>" is shown while that choice is made. The
 * others are disabled as well as hidden, so nothing of them is required or sent.
 */

import { onPanelForm } from './panel-form.js';

function showChosen(form) {
    form.querySelectorAll('[data-shown-for]').forEach((fields) => {
        const [name, value] = fields.dataset.shownFor.split(':');
        const shown = form.querySelector(`input[name="${name}"]:checked`)?.value === value;
        fields.classList.toggle('hidden', !shown);
        fields.disabled = !shown;
    });
}

export function init() {
    onPanelForm('#summary-report-form', (form) => {
        showChosen(form);
        form.addEventListener('change', () => showChosen(form));
    });
}
