"use strict";

const installed = new Set();
const modules = [];
let sequence = 0;
const MAX_BUFFER = 2 * 1024 * 1024;

function sample(module, operation, data, extra) {
    if (data === null || data.byteLength > MAX_BUFFER) return;
    send(Object.assign({ event: "sample", module, operation, sequence: ++sequence,
                         thread: Process.getCurrentThreadId(), time: Date.now() }, extra || {}), data);
}

function cryptoHook(module, rva, operation, decrypt) {
    Interceptor.attach(module.base.add(rva), {
        onEnter(args) {
            this.cryptoContext = args[0].toString();
            this.output = args[3];
            this.capacity = args[2].toInt32();
            if (this.capacity < 0 || this.capacity > MAX_BUFFER) {
                this.capacity = -1;
                return;
            }
            if (!decrypt) {
                try {
                    sample(module.name, operation, args[1].readByteArray(this.capacity),
                           { direction: "encrypt_input", length: this.capacity, context: this.cryptoContext });
                } catch (_) {}
            }
        },
        onLeave(result) {
            if (!decrypt || this.capacity < 0) return;
            const length = result.toInt32();
            if (length < 0 || length > this.capacity || length > MAX_BUFFER) return;
            try {
                sample(module.name, operation, this.output.readByteArray(length),
                       { direction: "decrypt_output", length, context: this.cryptoContext });
            } catch (_) {}
        }
    });
}

function install(name) {
    const module = Process.findModuleByName(name);
    if (module === null || installed.has(name.toLowerCase())) return false;
    if (name.toLowerCase() === "sl-net-p2p.dll") {
        cryptoHook(module, 0x13e1d0, "aes_encrypt", false);
        cryptoHook(module, 0x13dea0, "aes_decrypt", true);
        cryptoHook(module, 0x13e2c0, "chacha_encrypt", false);
        cryptoHook(module, 0x13dfe0, "chacha_decrypt", true);
    } else if (name.toLowerCase() === "slsdk.dll") {
        Interceptor.attach(module.base.add(0x4abc50), {
            onEnter(args) {
                // Record structure, never the license values.
                let fields = [];
                try {
                    const license = args[2].readUtf8String(16384);
                    const value = JSON.parse(license);
                    if (value !== null && typeof value === "object") fields = Object.keys(value);
                } catch (_) {}
                send({ event: "sdk_login", module: module.name, license_fields: fields, time: Date.now() });
            }
        });
        Interceptor.attach(module.base.add(0x4ac9a0), {
            onEnter(args) { this.type = args[1].toInt32(); },
            onLeave(result) {
                send({ event: "sdk_session", module: module.name, session_type: this.type,
                       result: result.toString(), time: Date.now() });
            }
        });
        Interceptor.attach(module.base.add(0x4ac310), {
            onEnter(args) {
                const length = args[3].toInt32();
                if (length < 0 || length > MAX_BUFFER) return;
                try {
                    sample(module.name, "session_send_data", args[2].readByteArray(length),
                           { session: args[1].toInt32(), length });
                } catch (_) {}
            }
        });
    } else return false;
    installed.add(name.toLowerCase());
    return true;
}

rpc.exports = {
    inspectModules() {
        return Process.enumerateModules().filter(m =>
            ["slsdk.dll", "sl-net-p2p.dll"].includes(m.name.toLowerCase())).map(m =>
            ({ name: m.name, path: m.path, size: m.size }));
    },
    install
};

Process.attachModuleObserver({
    onAdded(module) {
        if (["slsdk.dll", "sl-net-p2p.dll"].includes(module.name.toLowerCase())) {
            send({ event: "module", name: module.name, path: module.path, size: module.size });
        }
    }
});
