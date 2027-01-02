/**
 * Tag picker for the network scan's bulk actions
 * Usage: jobs.js calls window.initBulkTagPicker() once the scan form is swapped in
 */

import { tagPill } from './tag-pill.js';

// Initialize tag picker for bulk actions (network scan)
function initBulkTagPicker() {
    const tagsContainer = document.getElementById('bulk-tags-container');
    const tagInput = document.getElementById('bulk-tag-input');
    const hiddenInput = document.getElementById('bulk-tags-hidden');
    const browser = document.getElementById('bulk-tag-browser');
    const browserBtn = document.getElementById('bulk-tag-browser-btn');

    if (!tagsContainer || !tagInput || !hiddenInput) return;

    // Prevent double initialization
    if (tagsContainer.dataset.initialized === 'true') return;
    tagsContainer.dataset.initialized = 'true';

    let bulkTags = [];

    function renderTags() {
        tagsContainer.innerHTML = '';
        bulkTags.forEach(tag => {
            tagsContainer.appendChild(tagPill(tag, {
                pillClass: 'inline-flex items-center gap-1 px-2 py-0.5 bg-accent/10 text-accent-text rounded text-xs font-mono font-medium border border-accent/30 [&>span]:break-all',
                buttonClass: 'bulk-tag-remove rounded hover:text-fg transition-colors focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent',
                dataKey: 'tag',
            }));
        });

        // Update hidden input (comma-separated)
        hiddenInput.value = bulkTags.join(',');

        // Add event listeners to remove buttons
        tagsContainer.querySelectorAll('.bulk-tag-remove').forEach(btn => {
            btn.setAttribute('aria-label', `Remove ${btn.dataset.tag}`);
            btn.addEventListener('click', () => {
                const tag = btn.dataset.tag;
                bulkTags = bulkTags.filter(t => t !== tag);
                renderTags();
            });
        });
    }

    function addTag() {
        const tag = tagInput.value.trim();
        if (!tag) return;

        if (bulkTags.includes(tag)) {
            window.showToast?.('Tag already added', 'error');
            return;
        }

        bulkTags.push(tag);
        renderTags();
        tagInput.value = '';
        tagInput.focus();
    }

    function addTagFromBrowser(tag) {
        if (bulkTags.includes(tag)) return;
        bulkTags.push(tag);
        renderTags();
        if (tagInput) {
            tagInput.value = '';
            tagInput.focus();
        }
    }

    function toggleBrowser() {
        if (browser) {
            const hidden = browser.classList.toggle('hidden');
            browserBtn?.setAttribute('aria-expanded', String(!hidden));
        }
    }

    // Event listeners
    tagInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
            e.preventDefault();
            addTag();
        }
    });

    // Add button click handler
    const addBtn = document.getElementById('bulk-tag-add-btn');
    if (addBtn) {
        addBtn.addEventListener('click', addTag);
    }

    // Browser button click handler
    if (browserBtn) {
        browserBtn.addEventListener('click', toggleBrowser);
    }

    // Browser tag option click handlers
    document.querySelectorAll('.bulk-tag-browser-option').forEach(btn => {
        btn.addEventListener('click', () => {
            const tag = btn.dataset.tag;
            addTagFromBrowser(tag);
        });
    });

    // Expose functions globally for backward compatibility (check form may still use them)
    window.addBulkTag = addTag;
    window.addBulkTagFromBrowser = addTagFromBrowser;
    window.toggleBulkTagBrowser = toggleBrowser;

    // Initialize
    renderTags();
}

// jobs.js opens the bulk tag picker when htmx swaps the network-scan form in.
window.initBulkTagPicker = initBulkTagPicker;
