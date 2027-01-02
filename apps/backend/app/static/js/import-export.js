/**
 * Import/Export Module (ES6 Module)
 */

import { onPanelForm } from './panel-form.js';

function displayFileName(name) {
    const fileNameEl = document.getElementById('file-name');
    if (fileNameEl) {
        fileNameEl.textContent = `Selected: ${name}`;
        fileNameEl.classList.remove('hidden');
    }
}

function handleDrop(event, dropZone) {
    event.preventDefault();
    dropZone.removeAttribute('data-over');

    const files = event.dataTransfer.files;
    if (files.length > 0) {
        const fileInput = document.getElementById('file-input');
        if (fileInput) {
            fileInput.files = files;
            displayFileName(files[0].name);
        }
    }
}

function handleFileSelect(event) {
    const files = event.target.files;
    if (files.length > 0) {
        displayFileName(files[0].name);
    }
}

function setupDropZone(dropZone) {
    if (!dropZone) return;

    // Drag over
    dropZone.addEventListener('dragover', (e) => {
        e.preventDefault();
        dropZone.setAttribute('data-over', '');
    });

    // Drag leave
    dropZone.addEventListener('dragleave', () => {
        dropZone.removeAttribute('data-over');
    });

    // Drop
    dropZone.addEventListener('drop', (e) => {
        handleDrop(e, dropZone);
    });

    // Click to open file browser
    dropZone.addEventListener('click', () => {
        const fileInput = document.getElementById('file-input');
        if (fileInput) {
            fileInput.click();
        }
    });
}

function setupFileInput(fileInput) {
    if (!fileInput) return;

    fileInput.addEventListener('change', (e) => {
        handleFileSelect(e);
    });
}

/**
 * Initialize import/export module
 */
export function init() {
    onPanelForm('#import-form', () => {
        setupDropZone(document.getElementById('drop-zone'));
        setupFileInput(document.getElementById('file-input'));
    });
}
