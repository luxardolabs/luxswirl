/**
 * Settings - controls that save as they change, and a new metrics token (ES6 Module)
 */

/**
 * Copy the metrics token to the clipboard, and say so under its field for a moment
 */
function copyTokenToClipboard(text) {
    navigator.clipboard.writeText(text).then(() => {
        const confirmation = document.getElementById('copy-confirmation');
        if (!confirmation) return;
        confirmation.classList.replace('opacity-0', 'opacity-100');
        setTimeout(() => confirmation.classList.replace('opacity-100', 'opacity-0'), 2000);
    }).catch(err => {
        console.error('Failed to copy:', err);
        window.showToast?.('Failed to copy to clipboard. Please select and copy manually.', 'error');
    });
}

/**
 * Download metrics token as a text file
 */
function downloadToken(token) {
    // Create a blob with the token
    const blob = new Blob([token], { type: 'text/plain' });
    const url = URL.createObjectURL(blob);

    // Create a temporary link and trigger download
    const link = document.createElement('a');
    link.href = url;
    link.download = 'luxswirl-metrics-token.txt';
    document.body.appendChild(link);
    link.click();

    // Clean up
    document.body.removeChild(link);
    URL.revokeObjectURL(url);
}

/**
 * Initialize settings module
 */
export function init() {
    // A setting whose control saves on change (`data-autosubmit`) submits its form.
    document.addEventListener('change', (e) => {
        const control = e.target.closest?.('[data-autosubmit]');
        if (control?.form) control.form.requestSubmit();
    });

    document.addEventListener('click', (e) => {
        const target = e.target.closest('button');
        if (!target) return;

        if (target.hasAttribute('data-copy-token')) {
            e.preventDefault();
            copyTokenToClipboard(target.dataset.copyToken);
        }

        if (target.hasAttribute('data-download-token')) {
            e.preventDefault();
            downloadToken(target.dataset.downloadToken);
        }
    });
}
