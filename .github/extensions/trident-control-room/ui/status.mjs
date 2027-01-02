/**
 * Format the last synthetic snapshot and its successful-render count.
 * @param {string} generatedAt ISO timestamp returned by the snapshot endpoint.
 * @param {number} updates Number of snapshots rendered, including this one.
 * @returns {string} Plain text for the status element.
 */
export function formatStatus(generatedAt, updates) {
    return `Last snapshot: ${generatedAt} · Successful fetches: ${updates}`;
}
