/**
 * Status Pages Module (ES6 Module)
 */

import { onPanelForm } from './panel-form.js';

/** A status page's slug made from its name. */
function slugFrom(name) {
    return name
        .toLowerCase()
        .replace(/[^a-z0-9\s\-_]/g, '')
        .replace(/\s+/g, '-')
        .replace(/-+/g, '-')
        .substring(0, 50);
}

/**
 * Fill a new page's slug from its name as it is typed, until the slug is
 * written by hand. A page being edited has one, which is left alone.
 */
function setupSlugAutoGeneration() {
    const nameInput = document.getElementById('name');
    const slugInput = document.getElementById('slug');
    let filled = '';

    nameInput.addEventListener('input', () => {
        if (slugInput.value === filled) {
            filled = slugFrom(nameInput.value);
            slugInput.value = filled;
        }
    });
}

export function init() {
    onPanelForm('#status-page-form', setupSlugAutoGeneration);
}
