/**
 * Check detail panel functionality (ES6 Module)
 */

import { init as initLatencyChart } from './latency-chart.js';

// Toggle recent results accordion
function toggleRecentResults() {
    const content = document.getElementById('recent-results-content');
    const icon = document.getElementById('recent-results-icon');

    if (content && icon) {
        content.classList.toggle('hidden');
        icon.classList.toggle('rotate-180');
    }
}

// Toggle artifacts accordion
function toggleArtifacts() {
    const content = document.getElementById('artifacts-content');
    const icon = document.getElementById('artifacts-toggle-icon');

    if (content && icon) {
        if (content.classList.contains('hidden')) {
            content.classList.remove('hidden');
            icon.style.transform = 'rotate(180deg)';
        } else {
            content.classList.add('hidden');
            icon.style.transform = 'rotate(0deg)';
        }
    }
}

// Toggle step timings table (for synthetic checks)
function toggleStepTimings() {
    const table = document.getElementById('step-timings-table');
    const toggle = document.getElementById('step-timings-toggle');

    if (table && toggle) {
        if (table.classList.contains('hidden')) {
            table.classList.remove('hidden');
            toggle.textContent = 'Hide Details ▲';
        } else {
            table.classList.add('hidden');
            toggle.textContent = 'Show Details ▼';
        }
    }
}

// Open image in modal
function openImageModal(src, filename) {
    // Create modal overlay
    const modal = document.createElement('div');
    modal.className = 'fixed inset-0 z-50 flex items-center justify-center bg-canvas/95 p-4';
    modal.onclick = () => modal.remove();

    // Create image container
    const container = document.createElement('div');
    container.className = 'relative max-w-7xl max-h-full';
    container.onclick = (e) => e.stopPropagation();

    // Create close button
    const closeBtn = document.createElement('button');
    closeBtn.type = 'button';
    closeBtn.setAttribute('aria-label', 'Close');
    closeBtn.className = 'absolute -top-10 right-0 text-fg hover:text-accent-text transition-colors';
    closeBtn.innerHTML = `
        <svg class="w-8 h-8" fill="none" stroke="currentColor" viewBox="0 0 24 24">
            <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M6 18L18 6M6 6l12 12"/>
        </svg>
    `;
    closeBtn.onclick = () => modal.remove();

    // Create image
    const img = document.createElement('img');
    img.src = src;
    img.alt = filename;
    img.className = 'max-w-full max-h-[90vh] rounded-lg shadow-2xl';
    img.addEventListener('error', () => sayImageIsGone(img));

    // Create download link
    const downloadBtn = document.createElement('a');
    downloadBtn.href = src;
    downloadBtn.download = filename;
    downloadBtn.className = 'absolute -top-10 left-0 text-fg hover:text-accent-text transition-colors flex items-center gap-2';
    downloadBtn.innerHTML = `
        <svg class="w-6 h-6" fill="none" stroke="currentColor" viewBox="0 0 24 24">
            <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M4 16v1a3 3 0 003 3h10a3 3 0 003-3v-1m-4-4l-4 4m0 0l-4-4m4 4V4"/>
        </svg>
        <span>Download</span>
    `;

    container.appendChild(closeBtn);
    container.appendChild(downloadBtn);
    container.appendChild(img);
    modal.appendChild(container);
    document.body.appendChild(modal);
}


// A run's screenshot goes once a newer run of its check passes, and a panel left open
// can ask for it after that: say so in place of a broken image.
function sayImageIsGone(img) {
    const note = document.createElement('p');
    note.className = 'text-xs text-fg-subtle p-2';
    note.textContent = 'This screenshot could not be loaded: a newer run may have replaced it. Choose the run again to see what is kept.';
    img.replaceWith(note);
}

// Initialize module with event delegation
export function init() {
    // An image's error does not bubble, so it is caught on its way down.
    document.addEventListener('error', (e) => {
        if (e.target instanceof HTMLImageElement && e.target.hasAttribute('data-image-modal')) {
            sayImageIsGone(e.target);
        }
    }, true);

    // Initialize latency chart interactivity
    initLatencyChart();

    // Event delegation for accordion toggles and image clicks
    document.addEventListener('click', (e) => {
        const target = e.target.closest('button, img');
        if (!target) return;

        // Toggle recent results accordion
        if (target.hasAttribute('data-toggle-recent-results')) {
            e.preventDefault();
            toggleRecentResults();
        }

        // Toggle artifacts accordion
        if (target.hasAttribute('data-toggle-artifacts')) {
            e.preventDefault();
            toggleArtifacts();
        }

        // Toggle a synthetic check's step timings table
        if (target.hasAttribute('data-toggle-step-timings')) {
            e.preventDefault();
            toggleStepTimings();
        }

        // Open image modal
        if (target.hasAttribute('data-image-modal')) {
            e.preventDefault();
            const src = target.dataset.imageSrc || target.src;
            const filename = target.dataset.imageFilename || target.alt;
            openImageModal(src, filename);
        }
    });

    // Event delegation for check row selection (status-v2)
    document.addEventListener('click', (e) => {
        const checkRow = e.target.closest('.check-row');
        if (!checkRow) return;

        // The row's own classes mark the open one (macros/status.html)
        document.querySelectorAll('.check-row[aria-current]').forEach(row => row.removeAttribute('aria-current'));
        checkRow.setAttribute('aria-current', 'true');
    });

    // On a narrow screen the check opens under the list, out of sight: go to it, and
    // offer the way back.
    document.addEventListener('htmx:afterSettle', (e) => {
        if (!e.detail.requestConfig?.elt.matches('.check-row')) return;
        const list = document.getElementById('check-rows');
        const column = document.getElementById('check-detail-column');
        if (!list || !column) return;
        document.getElementById('back-to-checks').classList.remove('hidden');
        if (column.getBoundingClientRect().top >= list.getBoundingClientRect().bottom) {
            column.scrollIntoView();
        }
    });
    document.addEventListener('click', (e) => {
        if (!e.target.closest('[data-back-to-checks]')) return;
        const opened = document.querySelector('.check-row[aria-current]');
        (opened || document.getElementById('check-rows')).scrollIntoView({ block: 'center' });
        opened?.querySelector('h3 button')?.focus({ preventScroll: true });
    });
}

