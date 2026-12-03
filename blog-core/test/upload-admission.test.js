import assert from 'node:assert/strict';
import { once } from 'node:events';
import { mkdtemp, readdir, rm } from 'node:fs/promises';
import { request } from 'node:http';
import { tmpdir } from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { setTimeout as delay } from 'node:timers/promises';
import express from 'express';
import { cleanupOwnedUploads, createGalleryPhotoUpload, createUploadBudget, createUploadMiddleware } from '../src/middleware/upload.js';

const boundary = 'synthetic-upload-boundary';
const image = 'Content-Disposition: form-data; name="image"; filename="synthetic.png"';
const part = size => Buffer.concat([
    Buffer.from('--' + boundary + '\r\n' + image + '\r\nContent-Type: image/png\r\n\r\n'),
    Buffer.alloc(size, 1), Buffer.from('\r\n')
]);
const end = Buffer.from('--' + boundary + '--\r\n');

async function fixture(t, requestLimit) {
    const root = await mkdtemp(path.join(tmpdir(), 'upload-admission-'));
    const temporary = path.join(root, 'temp');
    const budget = createUploadBudget();
    const upload = createUploadMiddleware(temporary, { budget, requestLimit, limits: { fileSize: 6144 } });
    const gallery = createGalleryPhotoUpload(temporary, budget);
    const app = express();
    app.post('/post', upload.array('image', 25), async (req, res) => {
        const count = req.files.length;
        await cleanupOwnedUploads(req);
        res.status(201).json(count);
    });
    app.post('/gallery', async (req, res) => {
        const result = await gallery(req, res);
        await result.cleanup();
        if (!res.destroyed) res.sendStatus(result.error?.uploadStatus ?? 201);
    });
    app.use((error, req, res, _next) => {
        if (!res.destroyed) res.sendStatus(error.uploadStatus ?? 400);
    });
    const server = app.listen(0, '127.0.0.1');
    await once(server, 'listening');
    t.after(async () => {
        server.closeAllConnections();
        await new Promise(resolve => server.close(resolve));
        await rm(root, { recursive: true, force: true });
    });
    const send = (route = '/post', length) => {
        const req = request('http://127.0.0.1:' + server.address().port + route, {
            method: 'POST',
            headers: { 'Content-Type': 'multipart/form-data; boundary=' + boundary,
                'Connection': 'close', ...(length === undefined ? {} : { 'Content-Length': length }) }
        });
        const response = once(req, 'response').then(async ([res]) => {
            const chunks = [];
            for await (const chunk of res) chunks.push(chunk);
            return { status: res.statusCode, body: Buffer.concat(chunks).toString() };
        });
        // Some tests deliberately disconnect the client during an active upload.
        response.catch(() => {});
        return { req, response };
    };
    const directories = () => readdir(temporary).catch(error => {
        if (error.code === 'ENOENT') return [];
        throw error;
    });
    return { send, directories };
}

async function waitForDirectories(f, count) {
    for (let i = 0; i < 150; i++) {
        if ((await f.directories()).length === count) return;
        await delay(10);
    }
    assert.equal((await f.directories()).length, count);
}

test('editorial aggregate cap rejects declared and streamed oversize requests and admits a later valid upload', async t => {
    const f = await fixture(t, 8192);
    const declared = f.send('/post', 8193);
    declared.req.flushHeaders();
    assert.equal((await declared.response).status, 413);
    declared.req.destroy();
    assert.deepEqual(await f.directories(), []);

    const streamed = f.send();
    streamed.req.end(Buffer.concat([part(4200), part(4200), end]));
    assert.equal((await streamed.response).status, 413);
    assert.deepEqual(await f.directories(), []);

    const valid = f.send();
    valid.req.end(Buffer.concat([part(500), part(800), end]));
    assert.deepEqual(await valid.response, { status: 201, body: '2' });
    assert.deepEqual(await f.directories(), []);
});

test('concurrent editorial reservations share the byte budget with gallery uploads and release on abort', async t => {
    const f = await fixture(t);
    const first = f.send(), second = f.send();
    first.req.write(part(1024));
    second.req.write(part(1024));
    await waitForDirectories(f, 2);
    const blocked = f.send('/gallery');
    blocked.req.end(end);
    assert.equal((await blocked.response).status, 429);

    first.req.destroy();
    await waitForDirectories(f, 1);
    const admitted = f.send('/gallery');
    admitted.req.end(Buffer.concat([Buffer.from('--' + boundary + '\r\nContent-Disposition: form-data; name="uploadId"\r\n\r\nsynthetic\r\n'), end]));
    assert.equal((await admitted.response).status, 201);
    second.req.end(end);
    assert.equal((await second.response).status, 201);
    assert.deepEqual(await f.directories(), []);
});

test('declared small requests still share a four-request concurrency cap', async t => {
    const f = await fixture(t);
    const payload = part(1024);
    const active = Array.from({ length: 4 }, () => f.send('/post', payload.length + end.length));
    for (const { req } of active) req.write(payload);
    await waitForDirectories(f, 4);
    const blocked = f.send('/post', payload.length + end.length);
    blocked.req.end(Buffer.concat([payload, end]));
    assert.equal((await blocked.response).status, 429);
    for (const { req } of active) req.end(end);
    for (const { response } of active) assert.equal((await response).status, 201);
    const next = f.send('/post', payload.length + end.length);
    next.req.end(Buffer.concat([payload, end]));
    assert.equal((await next.response).status, 201);
    assert.deepEqual(await f.directories(), []);
});
