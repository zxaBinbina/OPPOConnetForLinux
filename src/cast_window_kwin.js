// A temporary KWin 6 script shared by local OPPO mirror viewers. Loaded from
// this file verbatim. Never pass a device name, app label or path as code.
"use strict";

const scriptName = "oppo-connect-mirror-windows-v1";
const viewers = new Map();
const timer = new QTimer();
let idle = 0;

function rect(r) {
    return {x: r.x, y: r.y, width: r.width, height: r.height};
}

function equal(a, b) {
    return Math.abs(a.x - b.x) < 1 && Math.abs(a.y - b.y) < 1 &&
           Math.abs(a.width - b.width) < 1 && Math.abs(a.height - b.height) < 1;
}

function inside(p, r) {
    return p.x >= r.x && p.x < r.x + r.width && p.y >= r.y && p.y < r.y + r.height;
}

function intersects(a, b) {
    return a.x < b.x + b.width && b.x < a.x + a.width &&
           a.y < b.y + b.height && b.y < a.y + a.height;
}

function edge(frame, area, output, others) {
    // Ignore corners on which the window is already partly off screen, panel
    // edges and internal seams (including monitors with different scales).
    const margin = 12, strip = 10;
    const left = output.x, top = output.y;
    const right = left + output.width, bottom = top + output.height;
    if (frame.width < strip * 2 || frame.height < strip * 2 ||
        frame.x < left - margin || frame.y < top - margin ||
        frame.x + frame.width > right + margin || frame.y + frame.height > bottom + margin)
        return null;
    const options = [];
    function add(distance, x, y) {
        if (Math.abs(distance) > margin) return;
        const target = {x, y, width: frame.width, height: frame.height};
        if (!others.some(other => intersects(target, other))) options.push(target);
    }
    if (area.x === left)
        add(frame.x - left, left + strip - frame.width, frame.y);
    if (area.x + area.width === right)
        add(frame.x + frame.width - right, right - strip, frame.y);
    if (area.y === top)
        add(frame.y - top, frame.x, top + strip - frame.height);
    if (area.y + area.height === bottom)
        add(frame.y + frame.height - bottom, frame.x, bottom - strip);
    return options.length ? options[0] : null;
}

function watch(w) {
    if (!w || !w.normalWindow || w.transient || w.resourceClass !== "oppo-connect-mirror" || w.pid <= 0)
        return;
    viewers.set(w, {flags: 0, pending: false, expires: 0, next: 0, wait: 0,
                    pinned: false, anchor: null, hidden: null});
}

function refresh(w, state, now) {
    if (state.expires < now) state.flags = 0;
    if (state.pending || state.next > now) return;
    state.pending = true;
    state.next = now + 300;
    // Only ask the matching local PID for its two settings and busy bit. No
    // cursor positions or window data ever leave the compositor.
    callDBus("local.oppo.Mirror.p" + w.pid, "/Mirror", "local.oppo.Mirror", "options", flags => {
        state.pending = false;
        state.expires = Date.now() + 1800;
        state.flags = Number.isInteger(flags) && flags >= 0 && flags <= 7 ? flags : 0;
    });
}

function update(w, state, now) {
    const pin = Boolean(state.flags & 1);
    if (pin !== state.pinned) {
        state.pinned = pin;
        if (pin) {
            state.wasAbove = w.keepAbove;
            state.wasBelow = w.keepBelow;
            w.keepAbove = true;
        } else if (w.keepAbove) {
            w.keepAbove = state.wasAbove;
            if (state.wasBelow) w.keepBelow = true;
        }
    }
    if (!(state.flags & 2) && !state.anchor) return;
    const frame = rect(w.frameGeometry);
    const moving = w.move || w.resize;
    const unavailable = moving || w.maximizeMode !== 0 || w.fullScreen || w.tile || !w.moveable;
    const output = w.output;
    const blocked = unavailable || !output || w.hidden || w.minimized || w.active ||
                    !(state.flags & 2) || (state.flags & 4);
    const hovered = inside(workspace.cursorPos, frame);
    if (state.anchor) {
        const original = state.anchor;
        const same = equal(frame, state.hidden);
        const unchanged = output && state.output === output && equal(state.bounds, output.geometry);
        const exposed = workspace.screens.some(s => s !== state.output && intersects(s.geometry, frame));
        if (!blocked && !hovered && same && unchanged && !exposed) return;
        // Don't undo an independent user move, maximize, tile or hotplug.
        const resized = Math.abs(frame.x - state.hidden.x) < 1 && Math.abs(frame.y - state.hidden.y) < 1;
        if ((same || resized) && !unavailable && workspace.screens.includes(state.output) &&
            equal(state.bounds, state.output.geometry)) {
            // Orientation changes can resize a hidden phone image. Keep the
            // new dimensions, while bringing the title bar back on screen.
            const b = state.bounds;
            frame.x = Math.max(b.x, Math.min(original.x, b.x + b.width - frame.width));
            frame.y = Math.max(b.y, Math.min(original.y, b.y + b.height - frame.height));
            w.frameGeometry = frame;
            if (hovered && !blocked) workspace.raiseWindow(w);
        }
        state.anchor = state.hidden = state.output = null;
        state.wait = 0;
        return;
    }
    if (blocked || hovered) {
        state.wait = 0;
        return;
    }
    if (!state.wait || !equal(frame, state.last)) {
        state.wait = now + 750;
        state.last = frame;
        return;
    }
    if (state.wait > now) return;
    const area = workspace.clientArea(KWin.MaximizeArea, w);
    const others = workspace.screens.filter(s => s !== output).map(s => rect(s.geometry));
    const target = edge(frame, area, output.geometry, others);
    if (target) {
        state.anchor = frame;
        state.hidden = target;
        state.output = output;
        state.bounds = rect(output.geometry);
        w.frameGeometry = target;
    }
    state.wait = 0;
}

function tick() {
    const now = Date.now();
    let needed = false;
    viewers.forEach((state, w) => {
        try {
            refresh(w, state, now);
            update(w, state, now);
            if (state.flags) needed = true;
        } catch (_) {
            // An output or window may disappear between signals.
            viewers.delete(w);
        }
    });
    if (needed) idle = 0;
    else if (++idle >= 25) {
        timer.stop();
        callDBus("org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting", "unloadScript", scriptName);
    }
}

workspace.windowAdded.connect(watch);
workspace.windowRemoved.connect(w => viewers.delete(w));
workspace.windowList().forEach(watch);
timer.interval = 100;
timer.timeout.connect(tick);
timer.start();
