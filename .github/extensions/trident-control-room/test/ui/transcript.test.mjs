// AC-3: the transcript is not read until Show; Hide stops reads, even when an old timer fires late.
import assert from "node:assert/strict";
import { test } from "node:test";

import { createTranscript } from "../../ui/js/lib/tracker-transcript.js";

const KEY = "cloud-task:42";
const BASE = "api/sessions/cloud-task%3A42/transcript";
const INTERVAL = 50;

/** A fake page API that records every request; GETs return one entry per read unless told otherwise. */
function fakeApi({ getStatus = 200 } = {}) {
    const calls = [];
    return {
        calls,
        gets: () => calls.filter(([method]) => method === "GET"),
        posts: () => calls.filter(([method]) => method === "POST"),
        async get(path) {
            calls.push(["GET", path]);
            if (getStatus !== 200) return { status: getStatus, body: { error: "forbidden" } };
            const after = Number(/[?&]after=(\d+)/.exec(path)?.[1] ?? NaN);
            return { status: 200, body: { entries: [{ seq: after, type: "user.message", data: { content: `e${after}` } }], next: after + 1 } };
        },
        async post(path, json) {
            calls.push(["POST", path, json]);
            return { status: 200, body: { shown: json?.show === true } };
        },
    };
}

/** A manual scheduler: timers run only when the test fires them. */
function manualTimers() {
    const timers = [];
    return {
        timers,
        live: () => timers.filter((timer) => !timer.cancelled),
        schedule(fn, ms) {
            const timer = { fn, ms, cancelled: false };
            timers.push(timer);
            return timer;
        },
        cancel(timer) {
            if (timer) timer.cancelled = true;
        },
    };
}

const settle = async () => {
    for (let i = 0; i < 5; i++) await new Promise((resolve) => setImmediate(resolve));
};

function setup(apiOptions) {
    const api = fakeApi(apiOptions);
    const clock = manualTimers();
    const transcript = createTranscript({ api, key: KEY, intervalMs: INTERVAL, schedule: clock.schedule, cancel: clock.cancel });
    return { api, clock, transcript };
}

test("nothing is read or scheduled before Show", async () => {
    const { api, clock, transcript } = setup();
    await settle();
    assert.deepEqual(api.calls, []);
    assert.deepEqual(clock.timers, []);
    assert.equal(transcript.state.shown, false);
});

test("Show posts show:true, reads from after=0 and polls from the returned cursor", async () => {
    const { api, clock, transcript } = setup();
    await transcript.show();
    await settle();
    assert.deepEqual(api.calls.slice(0, 2), [["POST", BASE, { show: true }], ["GET", `${BASE}?after=0`]]);
    assert.equal(transcript.state.shown, true);
    assert.equal(transcript.state.entries.length, 1);
    assert.equal(transcript.state.next, 1);
    const [pending] = clock.live();
    assert.ok(pending, "the next read is scheduled");
    assert.equal(pending.ms, INTERVAL);

    pending.fn();
    await settle();
    assert.deepEqual(api.gets().at(-1), ["GET", `${BASE}?after=1`]);
    assert.equal(transcript.state.entries.length, 2);
});

test("Hide posts show:false, clears entries and stops reads even if the old timer fires", async () => {
    const { api, clock, transcript } = setup();
    await transcript.show();
    await settle();
    const pending = clock.live();
    assert.equal(pending.length, 1);
    const reads = api.gets().length;

    await transcript.hide();
    await settle();
    assert.deepEqual(api.posts().at(-1), ["POST", BASE, { show: false }]);
    assert.equal(transcript.state.shown, false);
    assert.deepEqual(transcript.state.entries, []);
    assert.ok(pending[0].cancelled, "Hide cancels the scheduled read");

    // A callback that was already queued when Hide ran must not read.
    for (const timer of clock.timers) timer.fn();
    await settle();
    assert.equal(api.gets().length, reads);
    assert.deepEqual(clock.live(), []);
});

test("a 403 read marks transcripts off and stops polling", async () => {
    const { api, clock, transcript } = setup({ getStatus: 403 });
    await transcript.show();
    await settle();
    assert.equal(transcript.state.error, "off");
    assert.deepEqual(clock.live(), []);
    const reads = api.gets().length;
    for (const timer of clock.timers) timer.fn();
    await settle();
    assert.equal(api.gets().length, reads);
});

test("stop cancels polling without posting", async () => {
    const { api, clock, transcript } = setup();
    await transcript.show();
    await settle();
    const posts = api.posts().length;
    transcript.stop();
    await settle();
    assert.equal(api.posts().length, posts);
    assert.deepEqual(clock.live(), []);
});
