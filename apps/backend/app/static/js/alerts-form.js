/**
 * Alerts Form - Dynamic form handling for alert creation/editing (ES6 Module)
 */

import { onPanelForm } from './panel-form.js';

// What a new alert starts from: the alert defaults in Settings, as the form carries them.
const getAlertDefaults = () => {
    const form = document.getElementById('alert-form');
    return {
        consecutive_failures: Number(form?.dataset.consecutiveFailures) || 3,
        latency_threshold_ms: Number(form?.dataset.latencyThresholdMs) || 1000
    };
};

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
 * Update trigger config fields based on trigger type selection
 */
function updateTriggerConfig() {
    const triggerSelect = document.getElementById('trigger-type-select');
    const configFields = document.getElementById('trigger-config-fields');

    if (!triggerSelect || !configFields) return;

    const triggerType = triggerSelect.value;
    const defaults = getAlertDefaults();

    if (triggerType === 'status_change') {
        configFields.innerHTML = `
            <div class="space-y-4">
                <div>
                    <label class="label">Consecutive Failures <span class="text-red-400">*</span></label>
                    <input
                        type="number"
                        name="trigger_consecutive_failures"
                        class="input"
                        value="${defaults.consecutive_failures}"
                        min="1"
                        max="100"
                        required
                    >
                    <p class="text-xs text-dark-text-muted mt-1">Number of consecutive failures before triggering alert</p>
                </div>
            </div>
        `;
    } else if (triggerType === 'threshold') {
        configFields.innerHTML = `
            <div>
                <input type="hidden" name="trigger_threshold_metric" value="latency_ms">
                <label class="label" for="trigger_threshold_limit">Alert when a check is <span class="text-red-400">*</span></label>
                <select name="trigger_threshold_limit" id="trigger_threshold_limit" class="input mb-3" required>
                    <option value="value" selected>Past the latency below</option>
                    <option value="check">Degraded: up, and over its own limit</option>
                </select>
                <fieldset id="threshold-value-fields" class="min-w-0">
                <div class="grid grid-cols-2 gap-4">
                    <div>
                        <label class="text-xs text-dark-text-muted block mb-1">Operator</label>
                        <select name="trigger_threshold_operator" class="input" required>
                            <option value=">" selected>Greater than (&gt;)</option>
                            <option value=">=">Greater than or equal (&gt;=)</option>
                            <option value="<">Less than (&lt;)</option>
                            <option value="<=">Less than or equal (&lt;=)</option>
                            <option value="==">Equal to (==)</option>
                        </select>
                    </div>
                    <div>
                        <label class="text-xs text-dark-text-muted block mb-1">Threshold (milliseconds)</label>
                        <input
                            type="number"
                            name="trigger_threshold_value"
                            class="input"
                            value="${defaults.latency_threshold_ms}"
                            step="any"
                            required
                            placeholder="e.g., 1000"
                        >
                    </div>
                </div>
                <p class="text-xs text-dark-text-muted mt-2">Example: "&gt; 1000" alerts when response time exceeds 1 second</p>
                </fieldset>
                <p class="text-xs text-dark-text-muted mt-2">A check's own limit is its <strong>Degraded Over</strong> setting; one with none is never told of. A failing check is not degraded: a status alert tells of that</p>
            </div>
        `;
    } else if (triggerType === 'no_data' || triggerType === 'agent_offline') {
        const help = triggerType === 'no_data'
            ? 'Alert when a check has reported nothing for this many of its intervals (plus a minute\'s grace)'
            : 'Alert when an agent has sent no heartbeat for this many of its heartbeat intervals (plus a minute\'s grace)';
        configFields.innerHTML = `
            <div>
                <label class="label">Missed Intervals <span class="text-red-400">*</span></label>
                <input
                    type="number"
                    name="trigger_missed_intervals"
                    class="input"
                    value="3"
                    min="1"
                    max="100"
                    required
                >
                <p class="text-xs text-dark-text-muted mt-1">${help}</p>
            </div>
        `;
    } else if (triggerType === 'ssl_cert_expiry') {
        configFields.innerHTML = `
            <div>
                <label class="label">Alert When Certificate Expires In <span class="text-red-400">*</span></label>
                <p class="text-xs text-dark-text-muted mb-2">Select thresholds (use "Resend Interval" below to control frequency)</p>
                <div class="grid grid-cols-3 gap-2">
                    <label class="flex items-center gap-2 p-2 hover:bg-dark-bg-tertiary rounded cursor-pointer">
                        <input type="checkbox" name="trigger_days_threshold_7" value="7"
                               class="w-4 h-4 text-brand-500 bg-dark-bg-primary border-dark-border rounded">
                        <span class="text-sm">7 days</span>
                    </label>
                    <label class="flex items-center gap-2 p-2 hover:bg-dark-bg-tertiary rounded cursor-pointer">
                        <input type="checkbox" name="trigger_days_threshold_14" value="14"
                               class="w-4 h-4 text-brand-500 bg-dark-bg-primary border-dark-border rounded">
                        <span class="text-sm">14 days</span>
                    </label>
                    <label class="flex items-center gap-2 p-2 hover:bg-dark-bg-tertiary rounded cursor-pointer">
                        <input type="checkbox" name="trigger_days_threshold_21" value="21"
                               class="w-4 h-4 text-brand-500 bg-dark-bg-primary border-dark-border rounded">
                        <span class="text-sm">21 days</span>
                    </label>
                    <label class="flex items-center gap-2 p-2 hover:bg-dark-bg-tertiary rounded cursor-pointer">
                        <input type="checkbox" name="trigger_days_threshold_30" value="30" checked
                               class="w-4 h-4 text-brand-500 bg-dark-bg-primary border-dark-border rounded">
                        <span class="text-sm">30 days</span>
                    </label>
                    <label class="flex items-center gap-2 p-2 hover:bg-dark-bg-tertiary rounded cursor-pointer">
                        <input type="checkbox" name="trigger_days_threshold_60" value="60"
                               class="w-4 h-4 text-brand-500 bg-dark-bg-primary border-dark-border rounded">
                        <span class="text-sm">60 days</span>
                    </label>
                    <label class="flex items-center gap-2 p-2 hover:bg-dark-bg-tertiary rounded cursor-pointer">
                        <input type="checkbox" name="trigger_days_threshold_90" value="90"
                               class="w-4 h-4 text-brand-500 bg-dark-bg-primary border-dark-border rounded">
                        <span class="text-sm">90 days</span>
                    </label>
                </div>
            </div>
        `;
    } else {
        configFields.innerHTML = '';
    }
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
            updateTriggerConfig();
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
