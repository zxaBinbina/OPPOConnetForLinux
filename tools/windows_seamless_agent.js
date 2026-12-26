"use strict";

// Passive WinSock samples from the verified local devicespace.exe only.
// Account files, TLS APIs, keys and the remote-desktop process are never read.
// The successful local trace also advertised CSP=10502 on Windows.
const PORTS = new Set([10150, 10151, 10152, 10153, 10155, 10502]);
const MAX_SAMPLE = 65536;
const MAX_RECEIVE_CAPACITY = 2 * 1024 * 1024;
const MAX_DESCRIPTORS = 16;
const MAX_PENDING = 256;
const MAX_AGENT_BYTES = 64 * 1024 * 1024;
const pending = new Map();
const attached = new Set();
let installed = false;
let sequence = 0;
let sampledBytes = 0;
let budgetReported = false;
let ws = null;
let getPeer = null;
let getLocal = null;
let getWsaError = null;

function exported(module, name) {
    try { return module.getExportByName(name); } catch (_) { return null; }
}

function readAddress(pointer, length) {
    if (pointer.isNull() || length < 8 || length > 128) return null;
    try {
        const family = pointer.readU16();
        const port = (pointer.add(2).readU8() << 8) | pointer.add(3).readU8();
        if (family === 2 && length >= 16) {
            return { ip: Array.from(new Uint8Array(pointer.add(4).readByteArray(4))).join("."), port };
        }
        if (family === 23 && length >= 28) {
            const raw = new Uint8Array(pointer.add(8).readByteArray(16));
            const parts = [];
            for (let i = 0; i < 16; i += 2) parts.push(((raw[i] << 8) | raw[i + 1]).toString(16));
            return { ip: parts.join(":"), port };
        }
    } catch (_) {}
    return null;
}

function queryAddress(socket, fn) {
    if (fn === null) return null;
    try {
        const address = Memory.alloc(128), length = Memory.alloc(4);
        length.writeS32(128);
        if (fn(socket, address, length) !== 0) return null;
        return readAddress(address, length.readS32());
    } catch (_) { return null; }
}

function socketInfo(socket, remote) {
    // Both APIs only query existing socket endpoints; neither creates traffic.
    const local = queryAddress(socket, getLocal);
    const peer = remote || queryAddress(socket, getPeer);
    if (!PORTS.has(local && local.port) && !PORTS.has(peer && peer.port)) return null;
    return { socket: socket.toString(), local, peer };
}

function sample(operation, direction, info, bytes, extra) {
    if (info === null || bytes === null || bytes.byteLength === 0 || bytes.byteLength > MAX_SAMPLE) return;
    if (sampledBytes + bytes.byteLength > MAX_AGENT_BYTES) {
        if (!budgetReported) { send({ event: "agent_budget_reached" }); budgetReported = true; }
        return;
    }
    sampledBytes += bytes.byteLength;
    send(Object.assign({ event: "sample", operation, direction, sequence: ++sequence,
                         time: Date.now(), thread: Process.getCurrentThreadId(),
                         stream: Process.id + ":" + info.socket + ":" + direction }, info, extra || {}), bytes);
}

function hook(module, name, callbacks) {
    const address = exported(module, name);
    if (address === null) { send({ event: "api_unavailable", operation: name }); return; }
    const key = address.toString();
    if (attached.has(key)) return;
    try {
        Interceptor.attach(address, callbacks);
        attached.add(key);
        send({ event: "api_hooked", operation: name });
    } catch (_) { send({ event: "hook_error", operation: name }); }
}

function plainHook(module, name, transmit, datagram) {
    hook(module, name, {
        onEnter(args) {
            this.socket = args[0]; this.buffer = args[1]; this.capacity = args[2].toInt32();
            this.remote = datagram ? args[4] : null;
            this.remoteLength = datagram ? args[5] : null;
            this.info = null; this.bytes = null;
            const maximum = transmit ? MAX_SAMPLE : MAX_RECEIVE_CAPACITY;
            if (this.capacity <= 0 || this.capacity > maximum || this.buffer.isNull()) return;
            const remote = datagram && transmit ? readAddress(this.remote, args[5].toInt32()) : null;
            this.info = socketInfo(this.socket, remote);
            // A recvfrom socket may not be connected: its source address is read only on success.
            if (transmit && this.info !== null) {
                try { this.bytes = this.buffer.readByteArray(this.capacity); } catch (_) { this.info = null; }
            }
        },
        onLeave(result) {
            const length = result.toInt32();
            if (length <= 0 || length > this.capacity || length > MAX_SAMPLE) return;
            let info = this.info;
            if (datagram && !transmit && !this.remote.isNull() && !this.remoteLength.isNull()) {
                try { info = socketInfo(this.socket, readAddress(this.remote, this.remoteLength.readS32())); }
                catch (_) { return; }
            }
            if (info === null) return;
            try {
                const bytes = transmit ? this.bytes && this.bytes.slice(0, length) : this.buffer.readByteArray(length);
                sample(name, transmit ? "tx" : "rx", info, bytes, { datagram });
            } catch (_) {}
        }
    });
}

function descriptors(pointer, count, transmit) {
    if (pointer.isNull() || count <= 0 || count > MAX_DESCRIPTORS) return null;
    const stride = Process.pointerSize === 8 ? 16 : 8;
    const bufferOffset = Process.pointerSize === 8 ? 8 : 4;
    const maximum = transmit ? MAX_SAMPLE : MAX_RECEIVE_CAPACITY;
    const buffers = []; let total = 0;
    try {
        for (let i = 0; i < count; i++) {
            const item = pointer.add(i * stride), length = item.readU32();
            const data = item.add(bufferOffset).readPointer();
            total += length;
            if (length > maximum || total > maximum || (length > 0 && data.isNull())) return null;
            buffers.push({ pointer: data, length,
                           bytes: transmit && length > 0 ? data.readByteArray(length) : null });
        }
    } catch (_) { return null; }
    return total > 0 ? { buffers, total } : null;
}

function remember(key, entry) {
    if (pending.has(key)) { pending.delete(key); send({ event: "overlapped_reused" }); }
    if (pending.size >= MAX_PENDING) {
        pending.delete(pending.keys().next().value);
        send({ event: "pending_budget_reached" });
    }
    pending.set(key, entry);
}

function completed(entry, length, completion) {
    if (length <= 0 || length > entry.total || length > MAX_SAMPLE) return;
    let info = entry.info;
    if (entry.datagram && !entry.transmit && !entry.remote.isNull() && !entry.remoteLength.isNull()) {
        try { info = socketInfo(entry.socket, readAddress(entry.remote, entry.remoteLength.readS32())); }
        catch (_) { return; }
    }
    if (info === null) return;
    // One record per completed WinSock operation, including scatter/gather buffers.
    const data = new Uint8Array(length); let copied = 0;
    try {
        for (const buffer of entry.buffers) {
            const size = Math.min(buffer.length, length - copied);
            if (size > 0) {
                const part = entry.transmit ? buffer.bytes.slice(0, size) : buffer.pointer.readByteArray(size);
                data.set(new Uint8Array(part), copied); copied += size;
            }
            if (copied === length) break;
        }
        if (copied === length) sample(entry.operation, entry.transmit ? "tx" : "rx", info, data.buffer,
                                      { datagram: entry.datagram, completion });
    } catch (_) { send({ event: "buffer_unreadable", operation: entry.operation }); }
}

function wsaHook(module, name, transmit, datagram) {
    hook(module, name, {
        onEnter(args) {
            this.entry = null; this.key = null;
            const buffers = descriptors(args[1], args[2].toUInt32(), transmit);
            if (buffers === null || args[3].isNull()) return;
            const remote = datagram ? args[5] : null;
            const remoteLength = datagram ? args[6] : null;
            const endpoint = datagram && transmit ? readAddress(remote, args[6].toInt32()) : null;
            const info = socketInfo(args[0], endpoint);
            if (info === null && !(datagram && !transmit)) return;
            const overlapped = args[datagram ? 7 : 5];
            const entry = { ...buffers, operation: name, transmit, datagram, info, socket: args[0],
                            remote, remoteLength, bytesCount: args[3], time: Date.now() };
            this.entry = entry;
            if (!overlapped.isNull()) {
                this.key = overlapped.toString();
                // Register before entering WinSock: completion can arrive on another thread.
                remember(this.key, entry);
            }
        },
        onLeave(result) {
            if (this.entry === null) return;
            if (this.key !== null && pending.get(this.key) !== this.entry) return; // IOCP already consumed it.
            if (result.toInt32() === 0) {
                if (this.key !== null) pending.delete(this.key);
                try { completed(this.entry, this.entry.bytesCount.readU32(), "immediate"); } catch (_) {}
                return;
            }
            let error = 0;
            try { if (getWsaError !== null) error = getWsaError(); } catch (_) {}
            if (error !== 997 && this.key !== null) pending.delete(this.key); // WSA_IO_PENDING
        }
    });
}

function completionHooks(module) {
    hook(module, "GetQueuedCompletionStatus", {
        onEnter(args) { this.bytesCount = args[1]; this.overlapped = args[3]; },
        onLeave(result) {
            try {
                const pointer = this.overlapped.readPointer();
                if (pointer.isNull()) return;
                const key = pointer.toString(), entry = pending.get(key);
                if (entry === undefined) return;
                pending.delete(key);
                if (result.toInt32() !== 0) completed(entry, this.bytesCount.readU32(), "iocp");
            } catch (_) {}
        }
    });
    hook(module, "GetQueuedCompletionStatusEx", {
        onEnter(args) { this.entries = args[1]; this.capacity = args[2].toUInt32(); this.count = args[3]; },
        onLeave(result) {
            if (result.toInt32() === 0 || this.entries.isNull() || this.count.isNull()) return;
            try {
                const count = this.count.readU32();
                if (count > this.capacity || count > MAX_PENDING) return;
                const stride = Process.pointerSize === 8 ? 32 : 16;
                for (let i = 0; i < count; i++) {
                    const item = this.entries.add(i * stride);
                    const key = item.add(Process.pointerSize).readPointer().toString();
                    const entry = pending.get(key);
                    if (entry === undefined) continue;
                    pending.delete(key);
                    if (item.add(Process.pointerSize * 2).readPointer().isNull())
                        completed(entry, item.add(Process.pointerSize * 3).readU32(), "iocp_ex");
                }
            } catch (_) {}
        }
    });
}

function installWinSock(module) {
    if (ws !== null) return;
    ws = module;
    const peer = exported(module, "getpeername"), local = exported(module, "getsockname");
    if (peer !== null) getPeer = new NativeFunction(peer, "int", ["pointer", "pointer", "pointer"]);
    if (local !== null) getLocal = new NativeFunction(local, "int", ["pointer", "pointer", "pointer"]);
    const error = exported(module, "WSAGetLastError");
    if (error !== null) getWsaError = new NativeFunction(error, "int", []);
    for (const [name, transmit, datagram] of [["send", true, false], ["recv", false, false],
           ["sendto", true, true], ["recvfrom", false, true]]) plainHook(module, name, transmit, datagram);
    for (const [name, transmit, datagram] of [["WSASend", true, false], ["WSARecv", false, false],
           ["WSASendTo", true, true], ["WSARecvFrom", false, true]]) wsaHook(module, name, transmit, datagram);
    hook(module, "closesocket", {
        onEnter(args) {
            const socket = args[0].toString();
            for (const [key, entry] of pending) if (entry.socket.toString() === socket) pending.delete(key);
        }
    });
}

rpc.exports = {
    inspectProfile() {
        return { name: Process.mainModule.name, path: Process.mainModule.path,
                 platform: Process.platform, architecture: Process.arch };
    },
    install() {
        if (installed || Process.platform !== "windows" || Process.arch !== "x64" ||
            Process.mainModule.name.toLowerCase() !== "devicespace.exe") return false;
        installed = true;
        Process.attachModuleObserver({ onAdded(module) {
            const name = module.name.toLowerCase();
            if (name === "ws2_32.dll") installWinSock(module);
            if (name === "kernel32.dll" || name === "kernelbase.dll") completionHooks(module);
        }});
        setInterval(() => {
            const limit = Date.now() - 30000;
            for (const [key, entry] of pending) if (entry.time < limit) {
                pending.delete(key); send({ event: "pending_expired" });
            }
        }, 2000);
        Interceptor.flush();
        return true;
    }
};
