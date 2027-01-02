/**
 * Database Health - Growth Chart (ES6 Module)
 */

let growthChart = null;

/**
 * A design token of input.css as a color a canvas can draw with
 */
function token(name, alpha = 1) {
    const channels = getComputedStyle(document.documentElement).getPropertyValue(`--color-${name}`).trim();
    return `rgb(${channels} / ${alpha})`;
}

// What is drawn of a chart's parts, told apart by these in order: no state's color means a
// state here. A table's color and marker follow its place among the tables measured, never which
// of them are drawn, so a table looks the same every day. The marker tells it without color.
const SERIES_COLORS = ['#338ced', '#e76624', '#00a888', '#d28e05', '#e24d8b', '#0aac23', '#9887ef'];
const SERIES_MARKERS = ['circle', 'rect', 'triangle', 'rectRot', 'crossRot', 'star', 'rectRounded'];

/**
 * A place on an axis of megabytes, with as many decimals as tell it from the next one: an axis
 * from 0 to 1 that steps by 0.2 reads 0.2 MB, one that steps by 50 reads 50 MB
 */
function axisMb(value, index, ticks) {
    const step = ticks.length > 1 ? Math.abs(ticks[1].value - ticks[0].value) : 0;
    let decimals = 0;
    while (decimals < 6 && Math.abs(step - Number(step.toFixed(decimals))) > step / 1000) decimals += 1;
    return `${value.toFixed(decimals)} MB`;
}

/**
 * One kind of storage in the growth chart, stacked on the ones before it
 */
function storage(label, data, place) {
    return {
        label,
        data,
        borderColor: SERIES_COLORS[place],
        backgroundColor: `${SERIES_COLORS[place]}80`,
        pointStyle: SERIES_MARKERS[place],
        borderWidth: 1,
        tension: 0.3,
        fill: place === 0 ? 'origin' : '-1',
        pointRadius: 0,
        pointHoverRadius: 4,
        stack: 'storage',
    };
}

/**
 * Format timestamp for chart labels based on time range
 */
function formatChartLabel(timestamp, hours) {
    const date = new Date(timestamp);

    if (hours <= 24) {
        // Hourly: show time only
        return date.toLocaleTimeString('en-US', {
            hour: '2-digit',
            minute: '2-digit',
            hour12: false
        });
    } else if (hours <= 168) {
        // 7 days: show weekday + date
        return date.toLocaleDateString('en-US', {
            weekday: 'short',
            month: 'short',
            day: 'numeric'
        });
    } else {
        // 30+ days: show date only
        return date.toLocaleDateString('en-US', {
            month: 'short',
            day: 'numeric'
        });
    }
}

/**
 * Initialize or update the growth chart
 */
async function updateGrowthChart(hours) {
    const chartEl = document.getElementById('database-growth-chart');
    if (!chartEl) return;

    try {
        // The endpoint comes from the markup (data-url), resolved by route name.
        // It answers an HTML fragment whose data-points carries the series.
        const url = new URL(chartEl.dataset.url, window.location.origin);
        url.searchParams.set('hours', hours);
        const response = await fetch(url);
        if (!response.ok) {
            console.error('Error loading chart data:', response.status);
            return;
        }
        const fragment = new DOMParser().parseFromString(await response.text(), 'text/html');
        const pointsEl = fragment.getElementById('database-growth-data');
        const chartData = pointsEl ? JSON.parse(pointsEl.dataset.points || '[]') : [];

        // Prepare chart data
        const labels = chartData.map(d => formatChartLabel(d.timestamp, hours));
        const resultsData = chartData.map(d => d.results_mb);
        const artifactsData = chartData.map(d => d.artifacts_mb);
        const checksData = chartData.map(d => d.checks_mb);
        const agentMetricsData = chartData.map(d => d.agent_metrics_mb);

        // Destroy existing chart if it exists
        if (growthChart) {
            growthChart.destroy();
        }

        // Create stacked area chart showing storage by category
        growthChart = new Chart(chartEl, {
            type: 'line',
            data: {
                labels: labels,
                datasets: [
                    storage('Check Results', resultsData, 0),
                    storage('Artifacts', artifactsData, 1),
                    storage('Checks', checksData, 2),
                    storage('Agent Metrics', agentMetricsData, 3)
                ]
            },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                interaction: {
                    mode: 'index',
                    intersect: false,
                },
                plugins: {
                    legend: {
                        display: true,
                        position: 'top',
                        labels: {
                            color: token('fg-muted'),
                            padding: 15,
                            font: {
                                size: 12
                            },
                            usePointStyle: true,
                        }
                    },
                    tooltip: {
                        backgroundColor: token('canvas', 0.95),
                        titleColor: token('fg'),
                        bodyColor: token('fg-muted'),
                        borderColor: token('border'),
                        borderWidth: 1,
                        padding: 12,
                        displayColors: true,
                        callbacks: {
                            label: function(context) {
                                const value = context.parsed.y;
                                return `${context.dataset.label}: ${value.toFixed(2)} MB`;
                            },
                            footer: function(tooltipItems) {
                                let total = 0;
                                tooltipItems.forEach(item => {
                                    total += item.parsed.y;
                                });
                                return `Total: ${total.toFixed(2)} MB`;
                            }
                        },
                        footerColor: token('fg'),
                        footerFont: {
                            weight: 'bold',
                            size: 13
                        }
                    }
                },
                scales: {
                    y: {
                        stacked: true,
                        beginAtZero: true,
                        grid: {
                            color: token('border', 0.5),
                            drawBorder: false,
                        },
                        ticks: {
                            color: token('fg-subtle'),
                            callback: axisMb,
                        },
                        title: {
                            display: true,
                            text: 'Storage (MB)',
                            color: token('fg-subtle'),
                            font: {
                                size: 12,
                                weight: 'bold'
                            }
                        }
                    },
                    x: {
                        grid: {
                            color: token('border', 0.5),
                            drawBorder: false,
                        },
                        ticks: {
                            color: token('fg-subtle'),
                            maxRotation: 45,
                            minRotation: 45,
                            autoSkip: true,
                            maxTicksLimit: hours <= 24 ? 12 : 20,
                        }
                    }
                }
            }
        });
    } catch (error) {
        console.error('Failed to load growth chart:', error);
    }
}

let trendCharts = [];

/**
 * A day ('2026-12-28') as the axis shows it, whatever the browser's own timezone
 */
function dayLabel(day) {
    return new Date(`${day}T00:00:00Z`).toLocaleDateString('en-US', {
        month: 'short',
        day: 'numeric',
        timeZone: 'UTC'
    });
}

/**
 * What both maintenance charts share: days across, MB up from zero
 */
function trendOptions(stacked) {
    const ink = token('fg-muted');
    const hairline = token('border', 0.5);
    return {
        responsive: true,
        maintainAspectRatio: false,
        interaction: { mode: 'index', intersect: false },
        plugins: {
            legend: {
                position: 'top',
                labels: { color: ink, padding: 15, usePointStyle: true }
            },
            tooltip: {
                backgroundColor: token('canvas', 0.95),
                titleColor: token('fg'),
                bodyColor: ink,
                padding: 12,
                usePointStyle: true,
                callbacks: {
                    label: item => `${item.dataset.label}: ${item.parsed.y.toFixed(2)} MB`
                }
            }
        },
        scales: {
            y: {
                stacked,
                beginAtZero: true,
                grid: { color: hairline },
                ticks: { color: ink, callback: axisMb }
            },
            x: {
                stacked,
                grid: { display: false },
                ticks: { color: ink, maxRotation: 0, autoSkip: true, maxTicksLimit: 8 }
            }
        }
    };
}

/**
 * Draw the wasted space and the space given back, from the figures in the markup
 */
function drawMaintenanceTrend() {
    trendCharts.forEach(chart => chart.destroy());
    trendCharts = [];
    const source = document.getElementById('maintenance-trend');
    if (!source) return;
    const trend = JSON.parse(source.dataset.points);
    const labels = trend.days.map(dayLabel);

    const wastedEl = document.getElementById('wasted-space-chart');
    if (wastedEl) {
        trendCharts.push(new Chart(wastedEl, {
            type: 'line',
            data: {
                labels,
                datasets: trend.tables.map(table => ({
                    label: table.table,
                    data: table.wasted_mb,
                    borderColor: SERIES_COLORS[table.place],
                    backgroundColor: SERIES_COLORS[table.place],
                    borderWidth: 2,
                    pointStyle: SERIES_MARKERS[table.place],
                    pointRadius: 4,
                    pointHoverRadius: 6,
                    // A day nothing ran on is not zero: the line goes on past it.
                    spanGaps: true
                }))
            },
            options: trendOptions(false)
        }));
    }

    const givenEl = document.getElementById('given-back-chart');
    if (givenEl) {
        const bar = (label, data, color, pointStyle) => ({
            label,
            data,
            backgroundColor: color,
            pointStyle,
            // The card shows between the two parts of a day's bar.
            borderColor: token('surface'),
            borderWidth: { top: 2 },
            maxBarThickness: 24
        });
        trendCharts.push(new Chart(givenEl, {
            type: 'bar',
            data: {
                labels,
                datasets: [
                    bar('Database Maintenance', trend.given_back_mb, SERIES_COLORS[0], 'circle'),
                    bar('Full Vacuum', trend.given_back_full_mb, SERIES_COLORS[1], 'rect')
                ]
            },
            options: trendOptions(true)
        }));
    }
}

/**
 * Initialize event listeners
 */
function initDatabaseHealthChart() {
    // Initialize chart with default range (7 days)
    updateGrowthChart(168);
    drawMaintenanceTrend();

    // Listen for time range changes
    const rangeSelect = document.getElementById('growth-time-range');
    if (rangeSelect) {
        rangeSelect.addEventListener('change', (e) => {
            const hours = parseInt(e.target.value);
            updateGrowthChart(hours);
        });
    }
}

/**
 * Initialize database health module
 */
export function init() {
    // Initialize chart immediately if on database health page
    initDatabaseHealthChart();

    // Also initialize when HTMX swaps content (for refresh button)
    document.body.addEventListener('htmx:afterSwap', (event) => {
        if (event.detail.target.id === 'health-metrics') {
            // Small delay to ensure DOM is ready
            setTimeout(initDatabaseHealthChart, 100);
        }
    });
}
