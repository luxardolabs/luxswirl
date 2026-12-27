/**
 * Status page bulk selection and actions (ES6 Module)
 */

// A filter change swaps the whole body and this module is not run again, so nothing
// about the list shown is kept here: the page's #status-bulk-config holds the page
// size, the match count and the "Select all" state, and goes with its page.
function shownList() {
    const { total, perPage, selectAll } = document.getElementById('status-bulk-config').dataset;
    return { total: Number(total), perPage: Number(perPage), selectAll: selectAll === 'true' };
}

// true once "Select all N checks" is clicked, until a box is ticked or unticked:
// from then on only the boxes ticked on this page are selected.
function setSelectAll(on) {
    document.getElementById('status-bulk-config').dataset.selectAll = String(on);
}

// A delete's first click asks the server what it does. The answer, once shown, arms
// the button for this long; a click before it does nothing.
const DELETE_ARMED_MS = 10000;
// null until the first click; then its `timer`, which disarms it, is null until the
// answer is shown.
let deleteAsked = null;

function disarmDelete() {
    // An answer still on its way is of a selection there no longer is.
    if (deleteAsked && deleteAsked.timer === null) {
        htmx.trigger(document.getElementById('bulk-action-form'), 'htmx:abort');
    }
    clearTimeout(deleteAsked?.timer);
    deleteAsked = null;
    document.getElementById('bulk-delete-impact')?.replaceChildren();
}

// Ask what the delete `form` holds would do, and arm the button once that is shown.
function askDelete(form) {
    const asked = deleteAsked = { timer: null };
    htmx.ajax('POST', form.dataset.deleteImpact, {
        source: form, target: '#bulk-delete-impact', swap: 'innerHTML',
    }).then(() => {
        if (deleteAsked !== asked) return;
        if (document.getElementById('bulk-delete-impact')?.childElementCount) {
            asked.timer = setTimeout(disarmDelete, DELETE_ARMED_MS);
        } else {
            deleteAsked = null; // Refused: the next click asks again.
        }
    }, () => {
        if (deleteAsked === asked) deleteAsked = null;
    });
}

// Toggle selection mode
function toggleSelectionMode() {
    const checkboxes = document.querySelectorAll('.check-select');
    const bulkActions = document.getElementById('bulk-actions');
    const isHidden = checkboxes[0]?.classList.contains('hidden');

    checkboxes.forEach(cb => {
        if (isHidden) {
            cb.classList.remove('hidden');
        } else {
            cb.classList.add('hidden');
            cb.checked = false;
        }
    });

    if (isHidden) {
        bulkActions?.classList.remove('hidden');
        updateSelectionCount();
    } else {
        bulkActions?.classList.add('hidden');
        document.getElementById('modify-panel')?.classList.add('hidden');
        setSelectAll(false);
    }
}

// Update selection count
function updateSelectionCount() {
    disarmDelete(); // What it said is of the selection there was.
    const { total, perPage } = shownList();
    const checkboxes = document.querySelectorAll('.check-select:not(#select-all-page)');
    const checked = document.querySelectorAll('.check-select:not(#select-all-page):checked');
    const selectionCount = document.getElementById('selection-count');
    const selectAllNotice = document.getElementById('select-all-notice');
    const selectAllLink = document.getElementById('select-all-link');
    const selectAllCheckbox = document.getElementById('select-all-page');

    if (checked.length > 0) {
        selectionCount.textContent = `${checked.length} selected`;
    } else {
        selectionCount.textContent = '';
    }

    // Show "select all X checks" notice if all visible are checked but there are more pages
    if (checked.length === checkboxes.length && checked.length > 0 && total > perPage) {
        selectAllNotice.classList.remove('hidden');
        selectAllLink.textContent = `Select all ${total} checks`;
    } else {
        selectAllNotice.classList.add('hidden');
    }

    // Update select-all checkbox state
    if (checked.length === 0) {
        selectAllCheckbox.checked = false;
        selectAllCheckbox.indeterminate = false;
    } else if (checked.length === checkboxes.length) {
        selectAllCheckbox.checked = true;
        selectAllCheckbox.indeterminate = false;
    } else {
        selectAllCheckbox.checked = false;
        selectAllCheckbox.indeterminate = true;
    }
}

// Toggle select all on page
function toggleSelectAll(checked) {
    setSelectAll(false);
    const checkboxes = document.querySelectorAll('.check-select:not(#select-all-page)');
    checkboxes.forEach(cb => {
        cb.checked = checked;
    });
    requestAnimationFrame(() => {
        updateSelectionCount();
    });
}

// Select all matching checks (across all pages)
function selectAllMatching() {
    disarmDelete();
    setSelectAll(true);

    const selectionCount = document.getElementById('selection-count');
    const selectAllNotice = document.getElementById('select-all-notice');

    selectionCount.textContent = `All ${shownList().total} checks selected`;
    selectAllNotice.classList.add('hidden');

    // Check all visible boxes
    document.querySelectorAll('.check-select:not(#select-all-page)').forEach(cb => {
        cb.checked = true;
    });

    // Check the select-all checkbox
    const selectAllCheckbox = document.getElementById('select-all-page');
    if (selectAllCheckbox) {
        selectAllCheckbox.checked = true;
        selectAllCheckbox.indeterminate = false;
    }
}

// Clear selection
function clearSelection() {
    const checkboxes = document.querySelectorAll('.check-select');
    checkboxes.forEach(cb => { cb.checked = false; });
    const selectAllCheckbox = document.getElementById('select-all-page');
    if (selectAllCheckbox) {
        selectAllCheckbox.checked = false;
        selectAllCheckbox.indeterminate = false;
    }
    setSelectAll(false);
    updateSelectionCount();
}

// Get selected check IDs
function getSelectedIds() {
    if (shownList().selectAll) {
        return 'ALL';
    }
    const checkboxes = document.querySelectorAll('.check-select:not(#select-all-page):checked');
    return Array.from(checkboxes).map(cb => cb.dataset.checkId);
}

// Perform bulk action (enable, disable, delete)
function bulkAction(action) {
    const ids = getSelectedIds();
    const { total, selectAll } = shownList();
    const count = selectAll ? total : ids.length;

    if (count === 0) {
        return;
    }

    if (action === 'delete' && deleteAsked && deleteAsked.timer === null) {
        return;
    }
    const confirmed = action !== 'delete' || deleteAsked !== null;
    disarmDelete();

    // Populate hidden form and submit via HTMX
    const form = document.getElementById('bulk-action-form');
    document.getElementById('bulk-action-type').value = action;
    document.getElementById('bulk-select-all').value = selectAll ? 'true' : 'false';

    // Add check IDs if not select-all mode
    const container = document.getElementById('bulk-check-ids-container');
    container.innerHTML = '';
    if (!selectAll) {
        ids.forEach(id => {
            const input = document.createElement('input');
            input.type = 'hidden';
            input.name = 'check_ids';
            input.value = id;
            container.appendChild(input);
        });
    }

    if (!confirmed) {
        askDelete(form);
        return;
    }

    // Submit via HTMX (will handle HX-Trigger automatically)
    htmx.trigger(form, 'submit');
}

// Toggle modify panel
function toggleModifyPanel() {
    const panel = document.getElementById('modify-panel');
    if (panel) {
        panel.classList.toggle('hidden');
    }
}

// Bulk modify checks
function bulkModify() {
    const ids = getSelectedIds();
    const { total, selectAll } = shownList();
    const count = selectAll ? total : ids.length;

    if (count === 0) {
        return;
    }

    const form = document.getElementById('bulk-modify-form');

    // Say why a value outside its field's limits is not applied.
    if (!form.reportValidity()) {
        return;
    }

    // Check if any fields are filled (excluding hidden fields)
    const inputs = form.querySelectorAll('input[type="number"], select');
    let hasChanges = false;
    inputs.forEach(input => {
        if (input.value) hasChanges = true;
    });

    if (!hasChanges) {
        return;
    }

    // Set select_all hidden field
    document.getElementById('modify-select-all').value = selectAll ? 'true' : 'false';

    // Add check IDs if not select-all mode
    const container = document.getElementById('modify-check-ids-container');
    container.innerHTML = '';
    if (!selectAll) {
        ids.forEach(id => {
            const input = document.createElement('input');
            input.type = 'hidden';
            input.name = 'check_ids';
            input.value = id;
            container.appendChild(input);
        });
    }

    // Submit via HTMX (will handle HX-Trigger automatically)
    htmx.trigger(form, 'submit');
}

// Leave selection mode: no boxes shown or ticked, no toolbar, no Modify panel
function leaveSelectionMode() {
    if (!document.getElementById('status-bulk-config')) return;
    disarmDelete();
    document.querySelectorAll('.check-select').forEach(cb => {
        cb.classList.add('hidden');
        cb.checked = false;
    });
    document.getElementById('bulk-actions')?.classList.add('hidden');
    document.getElementById('modify-panel')?.classList.add('hidden');
    document.getElementById('bulk-modify-form')?.reset();
    setSelectAll(false);
}

// Every listener is on the document: the elements are swapped with the page.
export function init() {
    // A release while the page is open loads this module again at its new address.
    if (window.statusBulkReady) return;
    window.statusBulkReady = true;

    // A click on a row's checkbox selects it; it must not reach the row, whose
    // hx-get opens the check. Capture runs before the row's listener.
    document.addEventListener('click', (e) => {
        if (e.target.closest?.('.check-select')) e.stopPropagation();
    }, true);

    document.addEventListener('change', (e) => {
        if (e.target.id === 'select-all-page') {
            toggleSelectAll(e.target.checked);
        } else if (e.target.classList.contains('check-select')) {
            setSelectAll(false);
            updateSelectionCount();
        }
    });

    // Both sent to the body: an action is done, or Back restored a page as it was
    // left, but without the ticks its boxes had.
    document.addEventListener('bulkActionComplete', leaveSelectionMode);
    document.addEventListener('htmx:historyRestore', leaveSelectionMode);

    // Event delegation for the buttons and the "Select all N checks" link
    document.addEventListener('click', (e) => {
        if (e.target.closest('#select-all-link')) {
            e.preventDefault();
            selectAllMatching();
            return;
        }

        const target = e.target.closest('button');
        if (!target) return;

        if (target.id === 'toggle-selection-mode') {
            toggleSelectionMode();
        }

        // Bulk action buttons
        if (target.hasAttribute('data-bulk-action')) {
            e.preventDefault();
            bulkAction(target.dataset.bulkAction);
        }

        // Clear selection button
        if (target.hasAttribute('data-clear-selection')) {
            e.preventDefault();
            clearSelection();
        }

        // Toggle modify panel button
        if (target.hasAttribute('data-toggle-modify')) {
            e.preventDefault();
            toggleModifyPanel();
        }

        // Apply modifications button
        if (target.hasAttribute('data-apply-modifications')) {
            e.preventDefault();
            bulkModify();
        }

        // Cancel modifications button
        if (target.hasAttribute('data-cancel-modifications')) {
            e.preventDefault();
            toggleModifyPanel();
            document.getElementById('bulk-modify-form')?.reset();
        }
    });
}


// Loaded with <script type="module" src>, so the module self-initialises.
if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
} else {
    init();
}
