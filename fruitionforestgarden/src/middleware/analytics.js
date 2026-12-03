import { logSafeError, publicAnalyticsPath } from '@ffg/blog-core';
import Analytics from '../models/analytics.js';

// Track if analytics tables have been initialized
let initialized = false;

const analyticsMiddleware = (req, res, next) => {
    // Initialize analytics tables lazily (only once, after database is ready)
    if (!initialized) {
try {
    Analytics.init();
            initialized = true;
    console.log('✅ Analytics tables initialized successfully');
} catch (error) {
            // Only log error if it's not a "database not initialized" error
            if (!error.message.includes('Database not initialized')) {
    logSafeError(error, { request: req, event: 'analytics' });
            }
            // Don't block requests if analytics initialization fails
        }
}

    const page = req.method === 'GET' && publicAnalyticsPath(req.path);
    if (!page) return next();
    res.once('finish', () => {
        if (res.statusCode !== 200) return;
        try {
            Analytics.recordPageView(page, req.clientIp, req.get('Referrer'));
            if (req.session?.id) Analytics.recordUniqueVisitor(req.session.id);
        } catch (error) {
            logSafeError(error, { request: req, event: 'analytics' });
            // Don't let analytics errors break the site
        }
    });

    next();
};

export default analyticsMiddleware;
