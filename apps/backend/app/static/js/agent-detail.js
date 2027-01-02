/**
 * Agent detail page chart functionality (ES6 Module)
 */

/**
 * A design token of input.css as a color a canvas can draw with.
 */
function token(name, alpha = 1) {
    const channels = getComputedStyle(document.documentElement).getPropertyValue(`--color-${name}`).trim();
    return `rgb(${channels} / ${alpha})`;
}

/**
 * Get common chart options
 */
function getChartOptions(yAxisLabel, minY = undefined, maxY = undefined) {
    return {
        responsive: true,
        maintainAspectRatio: false,
        interaction: {
            mode: 'index',
            intersect: false,
        },
        plugins: {
            legend: {
                display: true,
                labels: {
                    color: token('fg-subtle'),
                    font: {
                        size: 11
                    }
                }
            },
            tooltip: {
                backgroundColor: token('canvas', 0.9),
                titleColor: token('fg'),
                bodyColor: token('fg-muted'),
                borderColor: token('border'),
                borderWidth: 1,
                padding: 10,
                displayColors: true,
            }
        },
        scales: {
            y: {
                beginAtZero: true,
                min: minY,
                max: maxY,
                title: {
                    display: true,
                    text: yAxisLabel,
                    color: token('fg-subtle'),
                    font: {
                        size: 11
                    }
                },
                grid: {
                    color: token('border', 0.5)
                },
                ticks: {
                    color: token('fg-subtle'),
                    font: {
                        size: 10
                    }
                }
            },
            x: {
                type: 'time',
                time: {
                    displayFormats: {
                        hour: 'HH:mm',
                        minute: 'HH:mm'
                    }
                },
                grid: {
                    color: token('border', 0.5)
                },
                ticks: {
                    color: token('fg-subtle'),
                    maxRotation: 0,
                    autoSkipPadding: 20,
                    font: {
                        size: 10
                    }
                }
            }
        }
    };
}

/**
 * Initialize CPU Usage Chart
 */
function initCPUChart(timestamps, cpuData) {
    const chartEl = document.getElementById('cpu-chart');
    if (!chartEl) return;

    new Chart(chartEl, {
        type: 'line',
        data: {
            labels: timestamps,
            datasets: [{
                label: 'CPU %',
                data: cpuData,
                borderColor: token('accent'),
                backgroundColor: token('accent', 0.1),
                tension: 0.4,
                fill: true,
                pointRadius: 2,
                pointHoverRadius: 4,
            }]
        },
        options: getChartOptions('CPU Usage (%)', 0, 100)
    });
}

/**
 * Initialize Memory Usage Chart
 */
function initMemoryChart(timestamps, memoryData) {
    const chartEl = document.getElementById('memory-chart');
    if (!chartEl) return;

    new Chart(chartEl, {
        type: 'line',
        data: {
            labels: timestamps,
            datasets: [{
                label: 'Memory (MB)',
                data: memoryData,
                borderColor: token('accent'),
                backgroundColor: token('accent', 0.1),
                tension: 0.4,
                fill: true,
                pointRadius: 2,
                pointHoverRadius: 4,
            }]
        },
        options: getChartOptions('Memory Usage (MB)', 0)
    });
}

/**
 * Initialize Queue Depth Chart
 */
function initQueueChart(timestamps, queueData) {
    const chartEl = document.getElementById('queue-chart');
    if (!chartEl) return;

    new Chart(chartEl, {
        type: 'line',
        data: {
            labels: timestamps,
            datasets: [{
                label: 'Queue Depth',
                data: queueData,
                borderColor: token('accent'),
                backgroundColor: token('accent', 0.2),
                tension: 0.4,
                fill: true,
                pointRadius: 2,
                pointHoverRadius: 4,
            }]
        },
        options: getChartOptions('Queue Depth', 0)
    });
}

/**
 * Initialize Checks Executed/Succeeded Chart
 */
function initChecksChart(timestamps, executedData, succeededData) {
    const chartEl = document.getElementById('checks-chart');
    if (!chartEl) return;

    new Chart(chartEl, {
        type: 'line',
        data: {
            labels: timestamps,
            datasets: [
                {
                    label: 'Executed',
                    data: executedData,
                    borderColor: token('fg-subtle'),
                    backgroundColor: token('fg-subtle', 0.1),
                    tension: 0.4,
                    fill: false,
                    pointRadius: 2,
                    pointHoverRadius: 4,
                },
                {
                    label: 'Succeeded',
                    data: succeededData,
                    borderColor: token('accent'),
                    backgroundColor: token('accent', 0.1),
                    tension: 0.4,
                    fill: true,
                    pointRadius: 2,
                    pointHoverRadius: 4,
                }
            ]
        },
        options: getChartOptions('Checks Count', 0)
    });
}

/**
 * Initialize File Descriptors Chart
 */
function initFDChart(timestamps, fdData) {
    const chartEl = document.getElementById('fd-chart');
    if (!chartEl) return;

    new Chart(chartEl, {
        type: 'line',
        data: {
            labels: timestamps,
            datasets: [{
                label: 'Open FDs',
                data: fdData,
                borderColor: token('accent'),
                backgroundColor: token('accent', 0.1),
                tension: 0.4,
                fill: true,
                pointRadius: 2,
                pointHoverRadius: 4,
            }]
        },
        options: getChartOptions('File Descriptors', 0)
    });
}

/**
 * Initialize Subprocesses Chart
 */
function initSubprocessChart(timestamps, subprocessData) {
    const chartEl = document.getElementById('subprocess-chart');
    if (!chartEl) return;

    new Chart(chartEl, {
        type: 'line',
        data: {
            labels: timestamps,
            datasets: [{
                label: 'Subprocesses',
                data: subprocessData,
                borderColor: token('accent'),
                backgroundColor: token('accent', 0.1),
                tension: 0.4,
                fill: true,
                pointRadius: 2,
                pointHoverRadius: 4,
            }]
        },
        options: getChartOptions('Subprocess Count', 0)
    });
}

/**
 * Initialize agent metrics charts
 */
function initAgentMetricsCharts() {
    const dataEl = document.getElementById('agent-metrics-data');
    if (!dataEl) {
        return;
    }

    try {
        const metricsData = JSON.parse(dataEl.textContent);
        const timestamps = metricsData.timestamps.map(t => new Date(t));

        // Create CPU chart
        initCPUChart(timestamps, metricsData.cpu_data);

        // Create Memory chart
        initMemoryChart(timestamps, metricsData.memory_data);

        // Create Queue Depth chart
        initQueueChart(timestamps, metricsData.queue_data);

        // Create Checks Executed/Succeeded chart
        initChecksChart(timestamps, metricsData.checks_executed, metricsData.checks_succeeded);

        // Create File Descriptors chart
        if (metricsData.fd_data) {
            initFDChart(timestamps, metricsData.fd_data);
        }

        // Create Subprocesses chart
        if (metricsData.subprocess_data) {
            initSubprocessChart(timestamps, metricsData.subprocess_data);
        }
    } catch (e) {
        console.error('Failed to initialize agent metrics charts:', e);
    }
}

/**
 * Initialize agent detail module
 */
export function init() {
    // Initialize charts immediately if data is available
    initAgentMetricsCharts();
}
