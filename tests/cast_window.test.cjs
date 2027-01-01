const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const test = require("node:test");
const vm = require("node:vm");

const source = readFileSync(require.resolve("../src/cast_window_kwin.js"), "utf8");

function fixture({window, area, others} = {}) {
    const screen = {geometry: {x: 0, y: 0, width: 1400, height: 900}};
    const w = {
        pid: 31, resourceClass: "oppo-connect-mirror", normalWindow: true, transient: false,
        keepAbove: false, keepBelow: false, active: false, move: false, moveable: true,
        maximizeMode: 0, output: screen, frameGeometry: {x: 0, y: 70, width: 390, height: 780},
        ...window,
    };
    const probe = {now: 100, flags: 3, raised: 0, queries: 0};
    const signals = name => ({connect(fn) { probe[name] = fn; }});
    const workspace = {
        screens: [screen, ...(others || [])], cursorPos: {x: 750, y: 200},
        windowAdded: signals("add"), windowRemoved: signals("remove"), windowList: () => [w],
        clientArea: () => area || screen.geometry, raiseWindow(o) { assert.equal(o, w); probe.raised++; },
    };
    class QTimer {
        timeout = signals("tick");
        start() {}
        stop() { probe.stopped = true; }
    }
    function callDBus(name, path, iface, method, arg) {
        if (method === "unloadScript") {
            assert.equal(arg, "oppo-connect-mirror-windows-v1");
            probe.unloaded = true;
            return;
        }
        assert.equal(name, "local.oppo.Mirror.p31");
        assert.equal(method, "options");
        probe.queries++;
        if (probe.flags !== null) arg(probe.flags);
    }
    vm.runInNewContext(source, {workspace, KWin: {MaximizeArea: 2}, QTimer, callDBus, Date: {now: () => probe.now}});
    function advance(ms) {
        for (let i = 0; i < ms && !probe.stopped; i += 100) {
            probe.tick();
            probe.now += 100;
        }
    }
    return {workspace, w, probe, advance};
}

test("only local viewer top levels are considered, the script leaves on last close", () => {
    const {probe, advance, w} = fixture();
    for (const change of [{resourceClass: "other"}, {normalWindow: false}, {pid: 0}, {transient: true}])
        probe.add({...w, ...change});
    advance(100);
    assert.equal(probe.queries, 1);
    probe.remove(w);
    advance(3000);
    assert.ok(probe.stopped && probe.unloaded);
});

test("pin and leave a 10 px strip, return to anchor on hover and revoke options", () => {
    const {probe, w, workspace, advance} = fixture({window: {keepBelow: true}});
    advance(700);
    assert.equal(w.frameGeometry.x, 0);
    assert.equal(w.keepAbove, true);
    advance(300);
    assert.equal(w.frameGeometry.x, -380);
    workspace.cursorPos.x = 3;
    advance(100);
    assert.equal(w.frameGeometry.x, 0);
    assert.equal(probe.raised, 1);
    workspace.cursorPos.x = 760;
    advance(1000);
    assert.equal(w.frameGeometry.x, -380);
    probe.flags = 0;
    advance(3000);
    assert.equal(w.keepAbove, false);
    assert.equal(w.keepBelow, true);
    assert.equal(w.frameGeometry.x, 0);
    assert.ok(probe.unloaded);
});

test("on all four external edges, avoid internal seams, panels and badly offscreen windows", () => {
    for (const [x, y, toX, toY] of [[0,70,-380,70], [1010,70,1390,70], [210,0,210,-770], [210,120,210,890],
                                      [-160,70,-160,70], [20,70,20,70]]) {
        const {w, advance} = fixture({window: {frameGeometry: {x,y,width:390,height:780}}});
        advance(1100);
        assert.deepEqual([w.frameGeometry.x, w.frameGeometry.y], [toX,toY]);
    }
    for (const options of [
        {area: {x: 50, y: 0, width: 1350, height: 900}},
        {others: [{geometry: {x: -900, y: 810, width: 900, height: 600}}]},
    ]) {
        const {w, advance} = fixture(options);
        advance(1200);
        assert.equal(w.frameGeometry.x, 0);
    }
});

test("suspend hiding on input, drag, tile, minimize, resize, maximize and fullscreen", () => {
    for (const window of [{active: true}, {move: true}, {resize: true}, {maximizeMode: 1}, {moveable: false},
                          {tile: {}}, {fullScreen: true}, {hidden: true}, {minimized: true}]) {
        const {w, advance} = fixture({window});
        advance(1400);
        assert.equal(w.frameGeometry.x, 0);
    }
    const {w, advance, probe} = fixture();
    advance(1200);
    probe.flags = 7;
    advance(1500);
    assert.equal(w.frameGeometry.x, 0);
    probe.flags = 3;
    advance(1500);
    assert.equal(w.frameGeometry.x, -380);
    w.frameGeometry = {x: 170, y: 100, width: 390, height: 780};
    advance(1200);
    assert.equal(w.frameGeometry.x, 170);
});

test("restore only our changes after rotation, a new neighboring output or a lost owner", () => {
    for (const mode of ["rotate", "plug", "lost"]) {
        const {w, advance, probe, workspace} = fixture();
        advance(1200);
        assert.equal(w.frameGeometry.x, -380);
        if (mode === "rotate") {
            w.frameGeometry = {...w.frameGeometry, width: 780, height: 390};
            advance(300);
            assert.equal(w.frameGeometry.width, 780);
        } else if (mode === "plug") {
            workspace.screens.push({geometry: {x: -1280, y: 0, width: 1280, height: 900}});
            advance(1200);
        } else {
            probe.flags = null;
            advance(5000);
            assert.equal(w.keepAbove, false);
            assert.ok(probe.unloaded);
        }
        assert.equal(w.frameGeometry.x, 0);
    }
});
