/**
 * Latency chart interactivity (ES6 Module)
 * Shows the point under the pointer, and a note of its value, on the charts macros/charts.html
 * draws. The drawing is stretched to its box, so both are elements placed over it.
 */

const ZONE = 'latency-chart-hover-zone';
const DOT_COLORS = { true: 'bg-state-up', false: 'bg-state-down' };
const STATUS_COLORS = { true: 'text-state-up-text', false: 'text-state-down-text' };
// Between the point and its note, in pixels.
const GAP = 12;

const isZone = (element) => Boolean(element?.classList?.contains(ZONE));

/** Gives `element` the color of `success`, and takes the other's away. */
function colorBy(element, colors, success) {
    element.classList.toggle(colors.true, success);
    element.classList.toggle(colors.false, !success);
}

function showPoint(zone) {
    const chart = zone.closest('[data-latency-chart]');
    const tooltip = chart?.querySelector('#latency-tooltip');
    const dot = chart?.querySelector('[data-chart-dot]');
    if (!tooltip || !dot) return;

    const { latency, timestamp, shown, pointX, pointY } = zone.dataset;
    const success = zone.dataset.success === 'true';
    const drawing = zone.ownerSVGElement.viewBox.baseVal;
    const x = (parseFloat(pointX) / drawing.width) * chart.clientWidth;
    const y = (parseFloat(pointY) / drawing.height) * chart.clientHeight;

    dot.classList.remove('hidden');
    colorBy(dot, DOT_COLORS, success);
    dot.style.left = `${x}px`;
    dot.style.top = `${y}px`;

    const date = new Date(timestamp);
    const status = tooltip.querySelector('#latency-tooltip-status');
    // Runs of a job are days apart, and are spelled out as the server writes them.
    tooltip.querySelector('#latency-tooltip-time').textContent = shown ? date.toLocaleString() : date.toLocaleTimeString();
    tooltip.querySelector('#latency-tooltip-latency').textContent = shown || `${parseFloat(latency).toFixed(1)} ms`;
    status.textContent = success ? 'Success' : 'Failed';
    colorBy(status, STATUS_COLORS, success);

    // Shown first, since what is not drawn has no size. It stands over the point, or under
    // one too near the top, and never past either side of the chart.
    tooltip.style.display = 'block';
    const left = Math.min(x - tooltip.offsetWidth / 2, chart.clientWidth - tooltip.offsetWidth);
    const above = y - tooltip.offsetHeight - GAP;
    tooltip.style.left = `${Math.max(0, left)}px`;
    tooltip.style.top = `${above >= 0 ? above : y + GAP}px`;
}

function hidePoint(chart) {
    chart.querySelector('[data-chart-dot]')?.classList.add('hidden');
    const tooltip = chart.querySelector('#latency-tooltip');
    if (tooltip) tooltip.style.display = 'none';
}

export function init() {
    // mouseover and mouseout bubble, so one pair of listeners serves every chart swapped in.
    document.addEventListener('mouseover', (e) => {
        if (isZone(e.target)) showPoint(e.target);
    });

    document.addEventListener('mouseout', (e) => {
        if (!isZone(e.target)) return;
        const chart = e.target.closest('[data-latency-chart]');
        // On to another strip of the same chart: that one's point takes this one's place.
        if (!chart || (isZone(e.relatedTarget) && chart.contains(e.relatedTarget))) return;
        hidePoint(chart);
    });
}
