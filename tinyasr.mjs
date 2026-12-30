// Thinny's installed TinyASR WASM file API. Only the models are shared across PIN attempts.
import { execFileSync } from 'node:child_process';
import { accessSync, constants, readFileSync } from 'node:fs';
import { createInterface } from 'node:readline';

accessSync('/usr/bin/ffmpeg', constants.X_OK);
const { instance } = await WebAssembly.instantiate(readFileSync('tinyasr.wasm'), {
    env: { now: () => performance.now() / 1000 },
});
const asr = instance.exports;

function put(bytes) {
    const ptr = asr.tinyasr_alloc(bytes.length);
    Buffer.from(asr.memory.buffer).set(bytes, ptr);
    return [ptr, bytes.length];
}

const error = asr.tinyasr_alloc(256);
const model = put(readFileSync('pl-cs-sk.tzf'));
const vad = put(readFileSync('silero_vad.onnx'));
const models = asr.tinyasr_load(...model, ...vad, error, 256);
if (!models) throw new Error('Cannot load TinyASR');
asr.tinyasr_dealloc(...model);
asr.tinyasr_dealloc(...vad);
const [language] = put(Buffer.from('cs\0'));
const lead = Buffer.alloc(320 * 16); // 320 ms of 8 kHz int16 silence before the caller's audio

function transcribe(pcm) {
    const audio = execFileSync('/usr/bin/ffmpeg', [
        '-nostdin', '-f', 's16le', '-ar', '8000', '-ac', '1', '-i', 'pipe:0',
        '-ar', '16000', '-f', 'f32le', 'pipe:1',
    ], { input: Buffer.concat([lead, pcm]), stdio: ['pipe', 'pipe', 'ignore'], timeout: 5000, maxBuffer: 4 << 20 });
    const file = asr.tinyasr_file_new(models, language, 4, error, 256);
    if (!file) throw new Error('Cannot start TinyASR');
    try {
        // Draining between pipe chunks changes which digits are heard. Finish the whole clip first.
        const [ptr, length] = put(audio);
        asr.tinyasr_file_push(file, ptr, length / 4);
        asr.tinyasr_dealloc(ptr, length);
        asr.tinyasr_file_finish(file);
        const words = [];
        for (let p; (p = asr.tinyasr_file_next(file));) {
            const memory = Buffer.from(asr.memory.buffer);
            const piece = memory.toString('utf8', p, memory.indexOf(0, p));
            for (const word of JSON.parse(piece)) words.push(word.text);
        }
        return words.join(' ');
    } finally {
        asr.tinyasr_file_free(file);
    }
}

console.log('ready');
for await (const line of createInterface({ input: process.stdin })) {
    console.log(JSON.stringify(transcribe(Buffer.from(line, 'base64'))));
}
