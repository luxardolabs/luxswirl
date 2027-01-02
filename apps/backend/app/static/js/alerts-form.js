/**
 * Alerts Form - Dynamic form handling for alert creation/editing (ES6 Module)
 */

import { onPanelForm } from './panel-form.js';

/**
 * Toggle check selector visibility based on is_global radio selection.
 * Disabled while hidden, so a box ticked under Specific is not sent with Global.
 */
function toggleCheckSelection(show) {
    const checkSelector = document.getElementById('check-selector');
    if (checkSelector) {
        checkSelector.classList.toggle('hidden', !show);
        checkSelector.disabled = !show;
    }
}

/**
 * An alert set to each check's own limit takes no latency: its fields are hidden, and
 * disabled so that they neither hold the form back nor are sent.
 */
function toggleThresholdValue(limit) {
    const fields = document.getElementById('threshold-value-fields');
    if (fields) {
        fields.classList.toggle('hidden', limit === 'check');
        fields.disabled = limit === 'check';
    }
}

/**
 * Put the chosen trigger type's own fields into the form, as the form's <template> of
 * that type draws them; none while no type is chosen.
 */
function updateTriggerConfig(triggerSelect) {
    const configFields = document.getElementById('trigger-config-fields');
    const templates = [...document.querySelectorAll('#alert-form template[data-trigger]')];
    const chosen = templates.find((each) => each.dataset.trigger === triggerSelect.value);
    configFields?.replaceChildren(...(chosen ? [chosen.content.cloneNode(true)] : []));
}

/**
 * Initialize alerts form module
 */
export function init() {
    // Event delegation for trigger type changes
    document.addEventListener('change', (e) => {
        const target = e.target;

        // Handle trigger type dropdown
        if (target.matches('#trigger_threshold_limit')) {
            toggleThresholdValue(target.value);
            return;
        }

        if (target.matches('#trigger-type-select')) {
            updateTriggerConfig(target);
        }

        // Handle is_global radio buttons
        if (target.matches('input[name="is_global"]')) {
            const isSpecific = target.value === 'false';
            toggleCheckSelection(isSpecific);
        }
    });

    // The check list follows the scope the form arrives with
    onPanelForm('#alert-form', (form) => {
        const specific = form.querySelector('input[name="is_global"][value="false"]');
        if (specific) {
            toggleCheckSelection(specific.checked);
        }
    });
}
