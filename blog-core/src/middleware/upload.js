import multer from 'multer';
import path from 'path';
import { randomUUID } from 'node:crypto';
import { promises as fs } from 'node:fs';
import { Transform } from 'node:stream';
import { pipeline } from 'node:stream/promises';
import { promisify } from 'node:util';
import { ownedUploadDirectory, reserveUploadFilename, recordOwnedUpload,
    removeOwnedUpload, cleanupOwnedUploads as removeOwnedFiles, trackOwnedUploadWork } from './owned-upload.js';
const MiB = 1024 * 1024;
const defaultFileSize = 50 * MiB;
const editorialRequestLimit = 128 * MiB;
const configuredFileSize = () => Math.max(1, parseInt(process.env.MAX_FILE_SIZE) || defaultFileSize);
const admitted = new WeakMap();

export function createUploadBudget() {
    let bytes = 0;
    let active = 0;
    return size => {
        if (active >= 4 || size > 256 * MiB - bytes) return null;
        bytes += size;
        active += 1;
        return () => {
            bytes -= size;
            active -= 1;
        };
    };
}

export function cleanupOwnedUploads(req, options) {
    const entry = admitted.get(req);
    if (!entry) return removeOwnedFiles(req, options);
    // Keep the reservation until disk writers and route processing have finished.
    entry.cleanup ??= removeOwnedFiles(entry.body, options).finally(entry.release);
    return entry.cleanup;
}

export async function verifyUploadCsrfToken(req) {
    try {
        return req.verifyCsrfToken(req.body?._csrf);
    } catch (error) {
        // Cleanup releases admission even if it fails. Preserve the verifier exception.
        await cleanupOwnedUploads(req).catch(() => {});
        throw error;
    }
}

function boundedMultipart(parse, maxBytes, reserve) {
    return (req, res, next) => {
        if (!req.is('multipart/form-data')) return parse(req, res, next);
        const tooLarge = Object.assign(new Error('Upload exceeds the total request limit.'), {
            code: 'LIMIT_REQUEST_SIZE', uploadStatus: 413
        });
        const reject = error => {
            if (!res.headersSent) res.set('Connection', 'close');
            return next(error);
        };
        const length = Number(req.headers['content-length']);
        if (length > maxBytes) return reject(tooLarge);
        // HTTP framing bounds a declared body; chunked requests reserve their full cap.
        const release = reserve(Number.isSafeInteger(length) && length >= 0 ? length : maxBytes);
        if (!release) return reject(Object.assign(new Error('Upload capacity is busy. Try again shortly.'), {
            code: 'LIMIT_UPLOAD_CAPACITY', uploadStatus: 429
        }));

        let remaining = maxBytes;
        const body = new Transform({
            transform(chunk, encoding, callback) {
                remaining -= chunk.length;
                if (remaining >= 0) return callback(null, chunk);
                if (!res.headersSent) res.set('Connection', 'close');
                req.unpipe(body);
                callback(tooLarge);
            }
        });
        body.headers = req.headers;
        admitted.set(req, { body, release });
        const interrupted = () => body.destroy(new Error('Upload interrupted.'));
        const onClose = () => { if (!req.complete) interrupted(); };
        let finished = false;
        const done = error => {
            if (finished) return;
            finished = true;
            req.removeListener('close', onClose);
            req.unpipe(body);
            req.body = body.body;
            req.file = body.file;
            req.files = body.files;
            if (!error) return next();
            if (!req.complete && !res.headersSent) res.set('Connection', 'close');
            cleanupOwnedUploads(req).then(() => next(error), next);
        };
        req.once('close', onClose);
        try { parse(body, res, done); }
        catch (error) { return done(error); }
        if (!finished) {
            if (req.destroyed) interrupted();
            else req.pipe(body);
        }
    };
}

// Configure multer for file uploads
export const createUploadMiddleware = (uploadsPath, { limits, budget = createUploadBudget(), requestLimit } = {}) => {
    const storage = multer.diskStorage({
        destination: (req, file, cb) => {
            ownedUploadDirectory(req, uploadsPath).then(directory => cb(null, directory), cb);
        },
        filename: (req, file, cb) => {
            // Generate unique filename with timestamp
            const timestamp = Date.now();
            const ext = path.extname(file.originalname);
            const basename = path.basename(file.originalname, ext);
            const filename = `${basename}-${timestamp}-${randomUUID()}${ext}`;
            reserveUploadFilename(req, filename).then(() => cb(null, filename), cb);
        }
    });

    const destination = promisify(storage.getDestination);
    const filename = promisify(storage.getFilename);
    storage._handleFile = (req, file, cb) => {
        const write = (async () => {
            const directory = await destination(req, file);
            const name = await filename(req, file);
            const info = { destination: directory, filename: name, path: path.join(directory, name) };
            const handle = await fs.open(info.path, 'wx', 0o600);
            const output = handle.createWriteStream({ autoClose: false });
            try {
                // Record the inode before streaming so cancellation can clean up partial files.
                await recordOwnedUpload(req, info);
                await pipeline(file.stream, output);
                return { ...info, size: output.bytesWritten };
            } finally {
                output.destroy();
                await handle.close();
            }
        })();
        trackOwnedUploadWork(req, write);
        write.then(info => cb(null, info), cb);
    };
    storage._removeFile = (req, file, cb) => {
        const removal = removeOwnedUpload(req, file);
        trackOwnedUploadWork(req, removal);
        removal.then(() => {
            delete file.destination;
            delete file.filename;
            delete file.path;
            cb(null);
        }, cb);
    };

    const fileFilter = (req, file, cb) => {
        // Allow images only
        if (file.mimetype.startsWith('image/')) {
            cb(null, true);
        } else {
            cb(new Error('Only image files are allowed'), false);
        }
    };

    const parser = multer({
        storage,
        fileFilter,
        limits: {
            fileSize: configuredFileSize(),
            ...limits
        }
    });
    const single = parser.single.bind(parser);
    const array = parser.array.bind(parser);
    parser.single = name => boundedMultipart(single(name),
        requestLimit ?? Math.min(editorialRequestLimit, parser.limits.fileSize + MiB), budget);
    parser.array = (name, count) => boundedMultipart(array(name, count), requestLimit ?? editorialRequestLimit, budget);
    return parser;
};

export function createGalleryPhotoUpload(uploadsPath, budget) {
    const fileSize = Math.min(configuredFileSize(), defaultFileSize);
    const parse = createUploadMiddleware(uploadsPath, {
        budget, requestLimit: fileSize + 16 * 1024,
        limits: { fileSize, files: 1, fields: 2, parts: 3, fieldSize: 512, fieldNameSize: 32, fieldNestingDepth: 0 }
    }).single('photo');
    return (req, res) => new Promise(resolve => {
        parse(req, res, error => resolve({ error, fields: req.body, file: req.file,
            cleanup: () => cleanupOwnedUploads(req) }));
    });
}

// Default upload middleware for backward compatibility
export const upload = createUploadMiddleware('./uploads/temp/');
