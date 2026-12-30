/**
 * The settings of a heartbeat, in its own form and in a group's (ES6 Module)
 *
 * The fields of the ways to say when a job runs that are not chosen are disabled as well
 * as hidden, so none of them is required or sent.
 */

import { onPanelForm } from './panel-form.js';

function showRuns(form) {
    const chosen = form.querySelector('input[name="runs"]:checked')?.value;
    form.querySelectorAll('[data-heartbeat-runs]').forEach((fields) => {
        const shown = fields.dataset.heartbeatRuns.split(' ').includes(chosen);
        fields.classList.toggle('hidden', !shown);
        fields.disabled = !shown;
    });
    const schedule = form.querySelector('#heartbeat-schedule');
    schedule.classList.toggle('hidden', chosen === 'every');
    return schedule;
}

function setUp(form) {
    showRuns(form);
    form.addEventListener('change', (event) => {
        if (event.target.name !== 'runs') return;
        // What was shown is the other kind's: ask again for this one's.
        const schedule = showRuns(form);
        if (event.target.value !== 'every') schedule.dispatchEvent(new Event('change'));
    });
}

export function init() {
    onPanelForm('form[data-heartbeat-settings]', setUp);
}
