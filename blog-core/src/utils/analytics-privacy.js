import { createHash } from 'node:crypto';

// Count public articles and categories by canonical slug, without recording raw request URLs.
export function publicAnalyticsPath(path) {
    if (['/', '/about', '/search'].includes(path)) return path;
    if (/^\/(?:post|category)\/[a-z0-9-]{1,480}\/?$/i.test(path)) return path.replace(/\/$/, '');
    return null;
}

export function referrerOrigin(value) {
    if (typeof value !== 'string' || value.length > 2048) return null;
    const url = URL.parse(value);
    if (!url || !['http:', 'https:'].includes(url.protocol) || url.username || url.password) return null;
    return url.origin;
}

export function analyticsVisitorKey(sessionId) {
    return 'sha256:' + createHash('sha256').update(sessionId).digest('hex');
}
