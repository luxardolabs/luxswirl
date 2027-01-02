/**
 * Check Assignment Selector - Tag-based agent selector for replicate/distribute modes (ES6 Module)
 */

import { onPanelForm } from './panel-form.js';
import { tagPill } from './tag-pill.js';

// The selector as stored, with what was changed here: its other keys are kept
let selector = {};
let selectorTags = [];
let availableTags = [];
// The open form's editor, kept across a change of mode
let editor = null;

/**
 * Render selector tags
 */
function renderTags() {
    const tagsContainer = document.getElementById('selector-tags-container');
    if (!tagsContainer) return;

    tagsContainer.innerHTML = '';
    selectorTags.forEach(tag => {
        tagsContainer.appendChild(tagPill(tag, {
            pillClass: 'inline-flex max-w-full items-center gap-1.5 break-all rounded border border-accent/40 bg-accent/15 px-2 py-1 font-mono text-xs text-accent-text',
            buttonClass: 'shrink-0 rounded hover:text-fg focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent',
            dataKey: 'removeSelectorTag',
        }));
    });

    sayWhatNoTagsMatch();
    updateBrowserButtons();
}

/**
 * What a selector with no tags matches, which its mode decides
 */
function sayWhatNoTagsMatch() {
    const note = document.getElementById('selector-no-tags');
    if (!note) return;
    note.classList.toggle('hidden', selectorTags.length > 0);
    note.textContent = document.getElementById('tag-match-mode')?.value === 'any'
        ? 'No tags chosen: under ANY, this matches no agent.'
        : 'No tags chosen: this matches every agent that has a tag.';
}

/**
 * The tags as changed: drawn, and posted
 */
function changeTags(tags) {
    selectorTags = tags;
    renderTags();
    postSelector({ tags });
}

/**
 * Update browser buttons state based on selected tags
 */
function updateBrowserButtons() {
    const browsers = [
        document.getElementById('tag-browser'),
        document.getElementById('tag-browser-bottom')
    ];

    browsers.forEach(browser => {
        if (!browser) return;

        const buttons = browser.querySelectorAll('[data-add-selector-tag-from-suggestion]');
        buttons.forEach(button => {
            const tag = button.dataset.addSelectorTagFromSuggestion;
            button.disabled = selectorTags.includes(tag);
        });
    });
}

/**
 * Post the selector with `changes`. Until then its field is disabled, and a save
 * leaves the stored selector alone.
 */
function postSelector(changes) {
    const field = document.getElementById('agent-selector-hidden');
    if (!field) return;

    selector = { ...selector, ...changes };
    // Any stored mode but "any" is read as "all", the only other one a save takes
    if (selector.match_mode && selector.match_mode !== 'any') selector.match_mode = 'all';
    field.value = JSON.stringify(selector);
    field.disabled = false;
}

/**
 * Draw the match mode (all/any)
 */
function drawMatchMode(mode) {
    const hiddenInput = document.getElementById('tag-match-mode');
    const allButton = document.getElementById('match-mode-all');
    const anyButton = document.getElementById('match-mode-any');
    const helpText = document.getElementById('match-mode-help');

    if (!hiddenInput || !allButton || !anyButton) return;

    // Update hidden input
    hiddenInput.value = mode;
    sayWhatNoTagsMatch();

    allButton.setAttribute('aria-pressed', String(mode === 'all'));
    anyButton.setAttribute('aria-pressed', String(mode !== 'all'));

    if (!helpText) return;
    const [name, rule] = mode === 'all'
        ? ['ALL tags (AND):', 'Agent must have ALL selected tags.']
        : ['ANY tag (OR):', 'Agent needs at least ONE of the selected tags.'];
    helpText.innerHTML = `
        <strong></strong> <span></span>
        <br>
        Simple tags: <code class="rounded bg-surface-2 px-1 py-0.5">production</code> or
        key:value pairs: <code class="rounded bg-surface-2 px-1 py-0.5">role:monitor</code>
    `;
    helpText.querySelector('strong').textContent = name;
    helpText.querySelector('span').textContent = rule;
}

/**
 * Show tag suggestions
 */
function showSuggestions(filter) {
    const suggestionsDiv = document.getElementById('tag-suggestions');
    if (!suggestionsDiv || !availableTags.length) return;

    const filtered = availableTags.filter(tag =>
        tag.toLowerCase().includes(filter.toLowerCase()) &&
        !selectorTags.includes(tag)
    );

    if (filtered.length === 0) {
        suggestionsDiv.classList.add('hidden');
        return;
    }

    suggestionsDiv.replaceChildren(...filtered.slice(0, 10).map(tag => {
        const suggestion = document.createElement('div');
        suggestion.className = 'px-4 py-2 hover:bg-surface-2 cursor-pointer text-sm font-mono text-fg transition-colors';
        suggestion.dataset.addSelectorTagFromSuggestion = tag;
        suggestion.textContent = tag;
        return suggestion;
    }));
    suggestionsDiv.classList.remove('hidden');
}

/**
 * Hide tag suggestions
 */
function hideSuggestions() {
    const suggestionsDiv = document.getElementById('tag-suggestions');
    if (suggestionsDiv) {
        setTimeout(() => suggestionsDiv.classList.add('hidden'), 200);
    }
}

/**
 * Add selector tag from input
 */
function addSelectorTag() {
    const tagInput = document.getElementById('selector-tag-input');
    if (!tagInput) return;

    const tag = tagInput.value.trim();
    if (!tag) return;

    if (selectorTags.includes(tag)) {
        window.showToast?.('Tag already added', 'error');
        return;
    }

    changeTags([...selectorTags, tag]);
    tagInput.value = '';
    tagInput.focus();
    hideSuggestions();
}

/**
 * Add selector tag from suggestion/browser
 */
function addSelectorTagFromSuggestion(tag) {
    if (selectorTags.includes(tag)) return;

    changeTags([...selectorTags, tag]);

    const tagInput = document.getElementById('selector-tag-input');
    if (tagInput) {
        tagInput.value = '';
        tagInput.focus();
    }
    hideSuggestions();
}

/**
 * Remove selector tag
 */
function removeSelectorTag(tag) {
    changeTags(selectorTags.filter(t => t !== tag));
}

/**
 * Toggle tag browser visibility
 */
function toggleTagBrowser() {
    const browser = document.getElementById('tag-browser');
    if (browser) {
        browser.classList.toggle('hidden');
        updateBrowserButtons(); // Update button states when showing browser
    }
}

/**
 * Set up the editor a form or a change of mode brought: the stored tags drawn and
 * left unposted, or a new selector, which is posted as it stands. A stored check that
 * shows no tags, or has no selector, gets one only when it is asked for
 */
function setUpEditor(element) {
    editor = element;
    const { stored, availableTags: known, showsTags } = JSON.parse(element.dataset.selectorEditor);
    availableTags = known;

    const tagInput = document.getElementById('selector-tag-input');
    tagInput.addEventListener('input', () => {
        const value = tagInput.value.trim();
        if (value.length > 0) {
            showSuggestions(value);
        } else {
            hideSuggestions();
        }
    });
    tagInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
            e.preventDefault();
            addSelectorTag();
        } else if (e.key === 'Escape') {
            hideSuggestions();
        }
    });
    tagInput.addEventListener('blur', hideSuggestions);

    selector = stored ?? {};
    selectorTags = selector.tags ?? [];
    renderTags();
    drawMatchMode(selector.match_mode === 'any' ? 'any' : 'all');
    if (showsTags && !stored) startSelector();
}

/**
 * A new selector by tag, posted from the start
 */
function startSelector() {
    selector = {};
    postSelector({ tags: [], match_mode: 'all' });
}

/**
 * Give a check whose selector the tags cannot show, or that has none, one by tag
 */
function replaceSelector() {
    document.getElementById('selector-kept').remove();
    document.getElementById('selector-by-tag').classList.remove('hidden');
    startSelector();
}

/**
 * Initialize check assignment selector module
 */
export function init() {
    // Event delegation for selector interactions
    document.addEventListener('click', (e) => {
        const target = e.target.closest('button, div, [data-set-match-mode], [data-toggle-selector-tag-browser], [data-remove-selector-tag], [data-add-selector-tag-from-suggestion], [data-replace-selector]');
        if (!target) return;

        // Set match mode
        if (target.hasAttribute('data-set-match-mode')) {
            e.preventDefault();
            drawMatchMode(target.dataset.setMatchMode);
            postSelector({ match_mode: target.dataset.setMatchMode });
        }

        // Choose agents by tag where the form shows no tags
        if (target.hasAttribute('data-replace-selector')) {
            e.preventDefault();
            replaceSelector();
        }

        // Toggle tag browser
        if (target.hasAttribute('data-toggle-selector-tag-browser')) {
            e.preventDefault();
            toggleTagBrowser();
        }

        // Remove selector tag
        if (target.hasAttribute('data-remove-selector-tag')) {
            e.preventDefault();
            removeSelectorTag(target.dataset.removeSelectorTag);
        }

        // Add tag from suggestion/browser
        if (target.hasAttribute('data-add-selector-tag-from-suggestion')) {
            e.preventDefault();
            addSelectorTagFromSuggestion(target.dataset.addSelectorTagFromSuggestion);
        }
    });

    // The check form as it opens: with its selector, or without one until a mode asks for it
    onPanelForm('form[data-existing-tags]', (form) => {
        editor = null;
        const arrived = form.querySelector('[data-selector-editor]');
        if (arrived) setUpEditor(arrived);
    });

    // Another mode brings the block again, empty: what the form already holds stays
    document.body.addEventListener('htmx:afterSettle', (event) => {
        if (event.detail.target.id !== 'assignment-selector-container') return;
        const arrived = event.detail.target.querySelector('[data-selector-editor]');
        if (!arrived || arrived === editor) return;
        if (editor) {
            arrived.replaceWith(editor);
        } else {
            setUpEditor(arrived);
        }
    });
}
