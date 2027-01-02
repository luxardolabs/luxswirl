/**
 * Agents page: the count of agents that wait for approval, and the edit form's tags.
 * What writes goes through htmx and the confirmed buttons of the templates.
 */

import { showToast } from './app.js';
import { onPanelForm } from './panel-form.js';
import { tagPill } from './tag-pill.js';

/**
 * Handle pending count updates from backend HX-Trigger events
 */
function initializePendingCountUpdates() {
    document.body.addEventListener('updatePendingCount', function(e) {
        const count = e.detail.count;
        const countEl = document.getElementById('pending-count');

        if (countEl) {
            countEl.textContent = count;
        }

        // If no more pending agents, remove the entire pending section
        if (count === 0) {
            const pendingSection = document.getElementById('pending-section');
            if (pendingSection) {
                pendingSection.remove();
            }
        }
    });
}

/**
 * Agent Tag Management
 */
let agentTags = [];
let tagsContainer = null;
let tagInput = null;
let hiddenInput = null;

function renderAgentTags() {
    if (!tagsContainer) return;
    tagsContainer.innerHTML = '';
    agentTags.forEach(tag => {
        tagsContainer.appendChild(tagPill(tag, {
            pillClass: 'inline-flex items-center gap-1 px-2 py-0.5 bg-accent/10 text-accent-text rounded text-xs font-mono font-medium border border-accent/30 [&>span]:break-all',
            buttonClass: 'rounded hover:text-fg transition-colors focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent',
            dataKey: 'removeAgentTag',
        }));
    });

    // Update hidden input (comma-separated)
    if (hiddenInput) {
        hiddenInput.value = agentTags.join(',');
    }
}

function addAgentTag() {
    if (!tagInput) return;
    const tag = tagInput.value.trim();
    if (!tag) return;

    if (agentTags.includes(tag)) {
        showToast('Tag already added', 'error');
        return;
    }

    agentTags.push(tag);
    renderAgentTags();
    tagInput.value = '';
    tagInput.focus();
}

function addAgentTagFromBrowser(tag) {
    if (agentTags.includes(tag)) return;
    agentTags.push(tag);
    renderAgentTags();
    if (tagInput) {
        tagInput.value = '';
        tagInput.focus();
    }
}

function removeAgentTag(tag) {
    agentTags = agentTags.filter(t => t !== tag);
    renderAgentTags();
}

function toggleAgentTagBrowser(button) {
    const browser = document.getElementById('agent-tag-browser');
    if (browser) {
        const hidden = browser.classList.toggle('hidden');
        button.setAttribute('aria-expanded', String(!hidden));
    }
}

function initializeAgentTags() {
    onPanelForm('#agent-edit-form', () => {
        tagsContainer = document.getElementById('agent-tags-container');
        tagInput = document.getElementById('agent-tag-input');
        hiddenInput = document.getElementById('agent-tags-hidden');

        // The stored tags, drawn as pills that can be removed
        agentTags = hiddenInput.value.split(',').map(t => t.trim()).filter(t => t);
        renderAgentTags();

        // Enter adds the tag typed, and does not submit the form
        tagInput.addEventListener('keydown', (e) => {
            if (e.key === 'Enter') {
                e.preventDefault();
                addAgentTag();
            }
        });

        // Saved: the page behind the panel lists the agent, so it is loaded again
        // once the message has been seen
        const resultEl = document.getElementById('agent-edit-result');
        new MutationObserver(() => {
            if (resultEl.querySelector('[data-status="success"]')) {
                setTimeout(() => {
                    document.body.dispatchEvent(new CustomEvent('refreshPage'));
                }, 1000);
            }
        }).observe(resultEl, { childList: true });
    });

    // Event delegation for tag actions
    document.addEventListener('click', (e) => {
        const target = e.target.closest('button');
        if (!target) return;

        // Toggle tag browser
        if (target.hasAttribute('data-toggle-agent-tags')) {
            e.preventDefault();
            toggleAgentTagBrowser(target);
        }

        // Add tag from browser
        if (target.hasAttribute('data-add-agent-tag')) {
            e.preventDefault();
            const tag = target.getAttribute('data-add-agent-tag');
            if (tag) {
                addAgentTagFromBrowser(tag);
            }
        }

        // Remove tag
        if (target.hasAttribute('data-remove-agent-tag')) {
            e.preventDefault();
            const tag = target.getAttribute('data-remove-agent-tag');
            if (tag) {
                removeAgentTag(tag);
            }
        }
    });
}

/**
 * Initialize agents module
 */
export function init() {
    initializePendingCountUpdates();
    initializeAgentTags();
}
