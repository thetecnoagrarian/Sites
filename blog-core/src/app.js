import express from 'express';
import session from 'express-session';
import SQLiteStoreFactory from 'better-sqlite3-session-store';
import morgan from 'morgan';
import helmet from 'helmet';
import path from 'path';
import { engine } from 'express-handlebars';
import flash from 'connect-flash';
import csrf from 'csrf';
import Database from 'better-sqlite3';
import rateLimit from 'express-rate-limit';
import compression from 'compression';
import multer from 'multer';
import { mkdirSync } from 'fs';
import { METHODS } from 'node:http';
import { compileIngressPeerTrust, normalizeClientIp } from './utils/client-ip.js';
import { compileTrustedRateLimitMatcher } from './utils/trusted-rate-limit.js';

import { setDatabase } from './models/db.js';
import { initializeDatabase } from './database/init.js';
import { attachUser } from './middleware/auth.js';
import { createGalleryPhotoUpload, createUploadBudget, createUploadMiddleware } from './middleware/upload.js';
import { mountMediaServing } from './middleware/media-serving.js';
import { isGalleryMediaRequest } from './admin/gallery-drafts.js';
import { createPostMediaGrantProvider } from './models/media-publication.js';
import Post from './models/post.js';
import Category from './models/category.js';
import logger from './utils/logger.js';
import { diagnosticMethod, diagnosticRoute, logSafeError, readDiagnosticProperty } from './utils/error-diagnostics.js';

morgan.token('blog-client-ip', req => req.clientIp);
morgan.token('blog-method', diagnosticMethod);
morgan.token('blog-route', diagnosticRoute);
const accessLogFormat = ':blog-client-ip :blog-method :blog-route :status :res[content-length] :response-time ms';

export function createGlobalErrorHandler(log = logger) {
    return (err, req, res, next) => {
        logSafeError(err, { request: req, event: 'global' }, log);

        // Like Express's final handler, close an already-started failed response.
        // Do not forward the private exception to its raw-stack logger.
        if (res.headersSent) return res.destroy();

        // Preserve the existing production/non-production HTTP response behavior.
        const locals = process.env.NODE_ENV === 'production' ? {} : {
            error: readDiagnosticProperty(err, 'message'), stack: readDiagnosticProperty(err, 'stack') };
        res.status(500).render('500', locals, (renderError, html) => {
            if (renderError) {
                logSafeError(renderError, { request: req, event: 'global' }, log);
                if (res.headersSent) return res.destroy();
                return res.status(500).type('text/plain').send('Internal Server Error');
            }
            res.send(html);
        });
    };
}

const normalizeBaseUrl = (baseUrl) => {
    if (!baseUrl || typeof baseUrl !== 'string') return '';
    return baseUrl.replace(/\/+$/, '');
};

const escapeXml = (value) => String(value)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&apos;');

const buildSitemapXml = (urls) => {
    const entries = urls.map(({ loc, lastmod }) => {
        const lastmodNode = lastmod ? `\n    <lastmod>${escapeXml(lastmod)}</lastmod>` : '';
        return `  <url>\n    <loc>${escapeXml(loc)}</loc>${lastmodNode}\n  </url>`;
    }).join('\n');

    return [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
        entries,
        '</urlset>',
        ''
    ].join('\n');
};

/**
 * Create a blog application with the given configuration
 * @param {Object} config - Configuration object
 * @param {string} config.siteName - Name of the site
 * @param {number} config.port - Port to run on
 * @param {string} config.databasePath - Path to SQLite database
 * @param {string} config.uploadsPath - Path to uploads directory
 * @param {string} config.viewsPath - Path to views directory (optional)
 * @param {string} config.publicPath - Path to public directory (optional)
 * @param {string} config.baseUrl - Public canonical base URL for the site (optional)
 * @param {Object} config.handlebarsHelpers - Additional Handlebars helpers (optional)
 * @param {RegExp[]} config.privateUploadPathPatterns - Upload URL paths to return as 404 (optional)
 * @param {Object} config.mediaPublicationProviders - Optional additional providers; managed posts always use SQLite
 * @param {Object} config.mediaPublicationIntegrityVerifiers - Optional checks of the securely opened managed file, before headers/304
 * @param {boolean} config.galleryAdminTraffic - Use separate FFG editor limits for authenticated gallery media requests
 * @returns {express.Application} - Configured Express app
 */
export function createBlogApp(config) {
    const {
        siteName = 'Blog',
        port = 3000,
        databasePath,
        uploadsPath,
        viewsPath,
        publicPath,
        baseUrl,
        handlebarsHelpers = {},
        privateUploadPathPatterns = [],
        mediaPublicationProviders = {},
        mediaPublicationIntegrityVerifiers = {},
        galleryAdminTraffic = false
    } = config;
    const canonicalBaseUrl = normalizeBaseUrl(baseUrl);

    if (!databasePath) {
        throw new Error('databasePath is required');
    }

    if (!uploadsPath) {
        throw new Error('uploadsPath is required');
    }

    const trustIngressPeer = compileIngressPeerTrust(process.env.TRUSTED_INGRESS_PEERS,
        process.env.NODE_ENV === 'production');

    // Ensure uploads directory exists
    try {
        mkdirSync(uploadsPath, { recursive: true });
    } catch (error) {
        // If directory creation fails, provide a helpful error message
        if (error.code === 'ENOENT' || error.code === 'EACCES') {
            throw new Error(
                `Cannot create uploads directory at "${uploadsPath}". ` +
                `Parent directory may not exist or you may not have permissions. ` +
                `For local development, ensure UPLOADS_PATH points to a writable location. ` +
                `Original error: ${error.message}`
            );
        }
        throw error;
    }

    const app = express();

    app.set('trust proxy', trustIngressPeer);
    app.use((req, res, next) => {
        const fromIngress = trustIngressPeer(req.socket.remoteAddress, 0);
        const forwardedIp = fromIngress && normalizeClientIp(req.headers['x-forwarded-for']);
        // Discard a list or malformed value in full before resolving req.ip.
        if (forwardedIp) req.headers['x-forwarded-for'] = forwardedIp;
        else delete req.headers['x-forwarded-for'];
        req.clientIp = normalizeClientIp(req.ip);
        req.clientIpEligibleForExemption = !fromIngress || Boolean(forwardedIp);
        next();
    });

    // Initialize database
    const db = initializeDatabase(databasePath);
    setDatabase(db);

    // Initialize SQLite session store
    const SQLiteStore = SQLiteStoreFactory(session);
    // The installed store dumps timer errors internally. Keep its exact expiry
    // query/schedule while routing that catch through project-owned diagnostics.
    class BoundedSQLiteStore extends SQLiteStore {
        clearExpiredSessions() {
            try {
                this.client.prepare("DELETE FROM sessions WHERE datetime('now') > datetime(expire)").run();
            } catch (error) { logSafeError(error, { event: 'session' }); }
        }
    }
    const sessionStore = new BoundedSQLiteStore({
        client: db,
        expired: {
            clear: true,
            intervalMs: 900000 // Clean up expired sessions every 15 minutes
        }
    });

    // Security middleware
    app.use(helmet({
        contentSecurityPolicy: {
            directives: {
                defaultSrc: ["'self'"],
                styleSrc: [
                    "'self'",
                    "'unsafe-inline'",
                    "https://cdnjs.cloudflare.com",
                    "https://cdn.jsdelivr.net",
                    "https://fonts.googleapis.com"
                ],
                scriptSrc: [
                    "'self'",
                    "'unsafe-inline'",
                    "https://cdn.jsdelivr.net"
                ],
                scriptSrcAttr: ["'self'", "'unsafe-inline'"],
                fontSrc: [
                    "'self'",
                    "https://cdnjs.cloudflare.com",
                    "https://cdn.jsdelivr.net",
                    "https://fonts.googleapis.com",
                    "https://fonts.gstatic.com"
                ],
                imgSrc: ["'self'", "data:", "blob:", "https://cdn.jsdelivr.net"],
                connectSrc: ["'self'", "https://cdn.jsdelivr.net", "data:"],
                objectSrc: ["'none'"],
                mediaSrc: ["'self'"],
                frameSrc: ["'none'"],
                formAction: ["'self'"],
            }
        },
        crossOriginEmbedderPolicy: true,
        crossOriginOpenerPolicy: true,
        crossOriginResourcePolicy: { policy: "same-site" },
        referrerPolicy: { policy: "strict-origin-when-cross-origin" }
    }));

    // Logging middleware
    app.use(morgan(accessLogFormat, {
        stream: {
            write: (message) => logger.info(message.trim())
        }
    }));

    // Compression and parsing middleware
    app.use(compression());
    app.use(express.json());
    app.use(express.urlencoded({ extended: true }));

    // Session configuration - using SQLite-backed session store
    app.use(session({
        store: sessionStore,
        secret: process.env.SESSION_SECRET,
        resave: false, // SQLite store handles this automatically
        saveUninitialized: true, // Save uninitialized sessions (needed for CSRF token)
        cookie: {
            secure: process.env.NODE_ENV === 'production', // Use secure cookies in production (HTTPS)
            httpOnly: true,
            sameSite: 'lax', // Change from 'strict' to 'lax' for better compatibility
            maxAge: 24 * 60 * 60 * 1000 // 24 hours
        },
        name: 'blog.sid' // Use a custom session name to avoid conflicts
    }));

    // Initialize CSRF protection
    const csrfProtection = new csrf();
    
    // CSRF protection middleware
    app.use((req, res, next) => {
        // Generate or verify CSRF token
        const secret = req.session.csrfSecret || csrfProtection.secretSync();
        if (!req.session.csrfSecret) {
            req.session.csrfSecret = secret;
            // Ensure session is saved when we set the CSRF secret
            req.session.save((err) => {
                if (err) logSafeError(err, { request: req, event: 'session' });
            });
        }
        
        // Always add CSRF token generation method
        req.csrfToken = () => csrfProtection.create(secret);
        // Multipart bodies become available only after Multer. Admin upload
        // routes call this same verifier after parsing their body.
        req.verifyCsrfToken = token => typeof token === 'string'
            && csrfProtection.verify(req.session.csrfSecret, token);
        
        // Skip CSRF validation for multipart form data (handled manually in routes)
        if (req.get('content-type') && req.get('content-type').includes('multipart/form-data')) {
            return next();
        }
        
        // Skip CSRF validation for GET, HEAD, OPTIONS
        if (['GET', 'HEAD', 'OPTIONS'].includes(req.method)) {
            return next();
        }
        
        // Validate CSRF token for POST, PUT, DELETE
        if (req.method === 'POST' || req.method === 'PUT' || req.method === 'DELETE') {
            const token = req.body._csrf || req.headers['x-csrf-token'];
            const sessionSecret = req.session.csrfSecret;
            
            if (!token) {
                console.error('CSRF token missing in request');
                return res.status(403).json({ error: 'Invalid CSRF token' });
            }
            
            if (!sessionSecret) {
                console.error('CSRF secret missing in session');
                return res.status(403).json({ error: 'Invalid CSRF token' });
            }
            
            if (!csrfProtection.verify(sessionSecret, token)) {
                console.error('CSRF token verification failed', { 
                    hasToken: !!token, 
                    hasSecret: !!sessionSecret
                });
                return res.status(403).json({ error: 'Invalid CSRF token' });
            }
        }
        
        next();
    });

    // Multer middleware for multipart/form-data parsing (MUST come after CSRF)
    const temporaryUploads = path.join(uploadsPath, 'temp');
    const uploadBudget = createUploadBudget();
    app.locals.upload = createUploadMiddleware(temporaryUploads, { budget: uploadBudget });
    if (galleryAdminTraffic) app.locals.galleryPhotoUpload = createGalleryPhotoUpload(temporaryUploads, uploadBudget);
    app.locals.uploadsPath = uploadsPath;

    // Make CSRF token available to all templates
    app.use((req, res, next) => {
        // Only set csrfToken if CSRF middleware was applied
        if (req.csrfToken) {
            res.locals.csrfToken = req.csrfToken();
        }
        next();
    });

    // Flash messages
    app.use(flash());

    // Static files with cache
    // TODO: Re-enable aggressive caching (30d, immutable) once design is finalized
    const staticPath = publicPath || path.join(process.cwd(), 'src/public');
    
    // Ensure image files are served with correct MIME type
    app.use((req, res, next) => {
        const pathLower = req.path.toLowerCase();
        if (pathLower.endsWith('.jpg') || req.path.endsWith('.JPG')) {
            res.type('image/jpeg');
        } else if (pathLower.endsWith('.png') || req.path.endsWith('.PNG')) {
            res.type('image/png');
        } else if (pathLower.endsWith('.jpeg')) {
            res.type('image/jpeg');
        } else if (pathLower.endsWith('.gif')) {
            res.type('image/gif');
        } else if (pathLower.endsWith('.webp')) {
            res.type('image/webp');
        }
        next();
    });
    
    mountMediaServing(app, { publicPath: staticPath, uploadsPath,
        privateUploadPathPatterns, publicationProviders: { ...mediaPublicationProviders, post: createPostMediaGrantProvider(db) },
        publicationIntegrityVerifiers: mediaPublicationIntegrityVerifiers });

    // Register Handlebars helpers
    const defaultHelpers = {
        formatDateInput: function(date) {
            if (!date) return '';
            const d = new Date(date);
            return d.toISOString().slice(0, 10);
        },
        formatDate: function(date) {
            if (!date) return '';
            const d = new Date(date);
            return d.toLocaleDateString('en-US', {
                year: 'numeric',
                month: 'long',
                day: 'numeric'
            });
        },
        eq: function(a, b) {
            return a == b;
        },
        gt: function(a, b) {
            return a > b;
        },
        json: function(obj) {
            return JSON.stringify(obj);
        },
        block: function(name, options) {
            return options.fn(this);
        },
        truncate: function(str, len) {
            if (!str || typeof str !== 'string') return '';
            if (str.length <= len) return str;
            return str.substring(0, len) + '...';
        }
    };

    const hbs = engine({
        extname: '.hbs',
        helpers: { ...defaultHelpers, ...handlebarsHelpers }
    });

    app.engine('hbs', hbs);
    app.set('view engine', 'hbs');
    
    // Set views path with fallback to core templates
    const viewsDir = viewsPath || path.join(process.cwd(), 'src/views');
    app.set('views', viewsDir);

    // Attach user to request if logged in
    app.use(attachUser);

    app.use((req, res, next) => {
        res.locals.siteBaseUrl = canonicalBaseUrl;
        next();
    });

    // Public crawler policy
    app.get('/index.html', (req, res) => {
        res.redirect(301, '/');
    });

    app.get('/robots.txt', (req, res) => {
        const lines = [
            'User-agent: *',
            'Allow: /'
        ];

        if (canonicalBaseUrl) {
            lines.push(`Sitemap: ${canonicalBaseUrl}/sitemap.xml`);
        }

        res.type('text/plain');
        res.send([...lines, ''].join('\n'));
    });

    app.get('/sitemap.xml', (req, res) => {
        if (!canonicalBaseUrl) {
            return res.status(404).type('application/xml').send(buildSitemapXml([]));
        }

        const urls = [
            { loc: `${canonicalBaseUrl}/` },
            { loc: `${canonicalBaseUrl}/about` }
        ];

        try {
            const categories = Category.findAll() || [];
            categories
                .filter(category => (
                    category
                    && category.slug
                    && Category.countPosts(category.id) > 0
                ))
                .forEach(category => {
                    urls.push({ loc: `${canonicalBaseUrl}/category/${encodeURIComponent(category.slug)}` });
                });

            const posts = Post.findAll(10000, 0) || [];
            posts
                .filter(post => post && post.slug)
                .forEach(post => {
                    urls.push({
                        loc: `${canonicalBaseUrl}/post/${encodeURIComponent(post.slug)}`
                    });
                });

            res.type('application/xml; charset=utf-8');
            res.send(buildSitemapXml(urls));
        } catch (error) {
            logSafeError(error, { request: req, event: 'sitemap' });
            res.status(500).type('application/xml').send(buildSitemapXml([]));
        }
    });

    // Request filtering middleware
    app.use((req, res, next) => {
        // Allow health check endpoint to bypass request filtering (needed for Docker health checks)
        if (req.path === '/health') {
            return next();
        }
        
        const userAgent = req.headers['user-agent'] || '';
        const clientIP = req.clientIp ?? 'unknown';
        const pathLower = req.path.toLowerCase();
        
        // Block requests for sensitive files
        const sensitivePaths = [
            '/.env', '/.env.local', '/.env.production',
            '/config/database.yml', '/config/secrets.yml',
            '/wp-admin', '/wp-login', '/phpmyadmin',
            '/adminer', '/.git', '/.svn', '/.htaccess',
            '/backup', '/backups', '/.backup'
        ];

        // Check for sensitive file requests
        if (sensitivePaths.some(path => pathLower.includes(path))) {
            logger.warn({ clientIP }, 'Sensitive file access attempt');
            return res.status(404).json({ error: 'Not found' });
        }

        // Log crawler/tool user agents without blocking public crawlable content.
        const botPatterns = [
            /bot/i, /crawler/i, /spider/i, /scraper/i,
            /curl/i, /wget/i, /python/i, /java/i,
            /nikto/i, /sqlmap/i, /nmap/i, /masscan/i,
            /zgrab/i, /gobuster/i, /dirb/i, /dirbuster/i
        ];

        if (botPatterns.some(pattern => pattern.test(userAgent))) {
            logger.info({ clientIP, route: diagnosticRoute(req) }, 'Crawler/tool user agent allowed');
        }
        
        next();
    });

    // Rate limiting for production security
    const matchesTrustedRateLimitClient = compileTrustedRateLimitMatcher(process.env.TRUSTED_IPS);
    app.use(rateLimit({
        skip: req => galleryAdminTraffic && req.user?.role === 'admin' && req.session?.userId === req.user.id
            && isGalleryMediaRequest(req.method, req.path),
        windowMs: parseInt(process.env.RATE_LIMIT_WINDOW_MS) || 15 * 60 * 1000, // 15 minutes default
        max: (req) => {
            const { clientIp, clientIpEligibleForExemption } = req;
            if (clientIpEligibleForExemption && clientIp && matchesTrustedRateLimitClient(clientIp)) return 10000;
            return parseInt(process.env.RATE_LIMIT_MAX_REQUESTS) || (process.env.NODE_ENV === 'production' ? 25 : 1000);
        },
        standardHeaders: true,
        legacyHeaders: false,
        message: 'Too many requests from this IP, please try again later.',
        keyGenerator: req => req.clientIp ?? 'unknown'
    }));

    // Health check endpoint
    app.get('/health', (req, res) => {
        res.status(200).json({ 
            status: 'ok', 
            timestamp: new Date().toISOString(),
            uptime: process.uptime(),
            environment: process.env.NODE_ENV || 'development',
            siteName
        });
    });

    // Site entrypoints must finish mounting middleware/routes before this boundary.
    let finalized = false;
    const setupFinalHandlers = () => {
        if (finalized) throw new Error('Application routes are already finalized');
        // Preserve not-found behavior; rendering failures reach the final handler too.
        app.use((req, res) => {
            logger.warn({ route: diagnosticRoute(req) }, '404 Not Found');
            res.status(404).render('404');
        });
        app.use(createGlobalErrorHandler());
        finalized = true;
        // Block use(), route() and HTTP-verb registration; settings reads work.
        // Adding routes later requires deliberately revisiting this boundary.
        const rejectLateRegistration = () => { throw new Error('Register application routes before setupFinalHandlers'); };
        app.use = rejectLateRegistration;
        app.route = rejectLateRegistration;
        app.all = rejectLateRegistration;
        for (const method of METHODS.map(value => value.toLowerCase())) {
            const register = app[method];
            app[method] = function (...args) {
                if (method === 'get' && args.length === 1) return register.apply(this, args);
                return rejectLateRegistration();
            };
        }
    };

    return { app, setupFinalHandlers };
}
