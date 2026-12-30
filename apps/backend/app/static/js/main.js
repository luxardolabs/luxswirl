/**
 * Entry point for the admin UI's ES6 modules.
 *
 * base.html loads this one file with <script type="module" src>; every page
 * module registers its own delegated listeners in init(), so the set below is
 * the whole first-party JS surface for the authenticated layout.
 */

import { init as initApp } from './app.js';
import { init as initCheckDetail } from './check-detail.js';
import { init as initAlertsForm } from './alerts-form.js';
import { init as initCheckForm } from './check-form.js';
import { init as initCheckAssertions } from './check-assertions.js';
import { init as initCheckAssignmentSelector } from './check-assignment-selector.js';
import { init as initAgentDetail } from './agent-detail.js';
import { init as initDatabaseHealth } from './database-health.js';
import { init as initSettings } from './settings.js';
import { init as initRegistrationKeys } from './registration-keys.js';
import { init as initAgents } from './agents.js';
import { init as initHeartbeatForm } from './heartbeat-form.js';
import { init as initImportExport } from './import-export.js';
import { init as initJobs } from './jobs.js';
import { init as initMaintenanceForm } from './maintenance-form.js';
import { init as initReportForm } from './report-form.js';
import { init as initStatusPages } from './status-pages.js';
import { init as initDependentsManager } from './dependents-manager.js';
import { init as initNetworkScanDetail } from './network-scan-detail.js';
import { init as initOwnOrigin } from './own-origin.js';

function initAll() {
    initApp();
    initCheckDetail();
    initAlertsForm();
    initCheckForm();
    initCheckAssertions();
    initCheckAssignmentSelector();
    initAgentDetail();
    initDatabaseHealth();
    initSettings();
    initRegistrationKeys();
    initAgents();
    initHeartbeatForm();
    initImportExport();
    initJobs();
    initMaintenanceForm();
    initReportForm();
    initStatusPages();
    initDependentsManager();
    initNetworkScanDetail();
    initOwnOrigin();
}

if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initAll);
} else {
    initAll();
}
