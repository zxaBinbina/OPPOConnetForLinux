"use strict";

const installed = new Set();
const modules = [];
const installedCallbacks = new Set();
let sequence = 0;
const MAX_BUFFER = 2 * 1024 * 1024;
const PROFILE_MODULES = new Set(["slsdk.dll", "sl-net-p2p.dll", "sl-client-desktop.dll", "sl-client-ortc.dll"]);
const BULK_OPERATIONS = new Set(["aes_encrypt", "aes_decrypt", "chacha_encrypt", "chacha_decrypt",
                                 "desktop_send_buffer", "ortc_channel_send"]);
let bulkLimit = 8 * 1024 * 1024;
let bulkBytes = 0;
let bulkStopped = false;

function allowSample(operation, length) {
    if (!BULK_OPERATIONS.has(operation)) return true;
    if (bulkStopped) return false;
    if (bulkBytes + length > bulkLimit) {
        bulkStopped = true;
        send({ event: "bulk_budget_reached", bytes: bulkBytes, time: Date.now() });
        return false;
    }
    return true;
}

function sample(module, operation, data, extra) {
    if (data === null || data.byteLength > MAX_BUFFER) return;
    if (!allowSample(operation, data.byteLength)) return;
    if (BULK_OPERATIONS.has(operation)) bulkBytes += data.byteLength;
    send(Object.assign({ event: "sample", module, operation, sequence: ++sequence,
                         thread: Process.getCurrentThreadId(), time: Date.now() }, extra || {}), data);
}

function readBoundedUtf8(pointer, maximum) {
    if (pointer.isNull()) throw new Error("null string");
    for (let length = 0; length < maximum; length++) {
        if (pointer.add(length).readU8() === 0) return pointer.readUtf8String(length);
    }
    throw new Error("string limit exceeded");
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
                if (!allowSample(operation, this.capacity)) return;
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
            if (!allowSample(operation, length)) return;
            try {
                sample(module.name, operation, this.output.readByteArray(length),
                       { direction: "decrypt_output", length, context: this.cryptoContext });
            } catch (_) {}
        }
    });
}

function rawBufferHook(module, rva, operation, options = {}) {
    const address = typeof rva === "number" ? module.base.add(rva) : rva;
    Interceptor.attach(address, {
        onEnter(args) {
            // Verified x64 ABI: this, raw buffer, size_t/u32 buffer length.
            const data = args[options.dataIndex ?? 1], size = args[options.lengthIndex ?? 2];
            if (data.isNull() || size.compare(ptr(MAX_BUFFER)) > 0) return;
            const length = size.toUInt32();
            if (length < (options.minimum ?? 8)) return;
            if (!allowSample(operation, length)) return;
            try {
                const extra = { direction: options.direction || "business_input", length,
                                context: args[0].toString() };
                if (options.framing !== undefined) extra.framing = options.framing;
                if (options.channelIndex !== undefined) {
                    extra.channel = readBoundedUtf8(args[options.channelIndex], 256);
                }
                sample(module.name, operation, data.readByteArray(length), extra);
            } catch (_) {}
        }
    });
}

function clientBootstrapHook(module, rva) {
    Interceptor.attach(module.base.add(rva), {
        onEnter(args) {
            let fields = [], recovered = false, length = 0, prefixLength = 0;
            try {
                // IAcceptorRaw::Login receives the already-appended descriptor.
                // Keep only known field names and lengths, never session values.
                const license = readBoundedUtf8(args[3], 65536);
                length = license.length;
                const separator = license.lastIndexOf(":{");
                if (separator >= 0) {
                    const value = JSON.parse(license.slice(separator + 1));
                    if (value !== null && typeof value === "object" && !Array.isArray(value)) {
                        const names = ["protocol", "service_id", "clients", "channels", "platform", "version"];
                        fields = names.filter(name => Object.prototype.hasOwnProperty.call(value, name));
                        recovered = fields.length === names.length;
                        prefixLength = separator;
                    }
                }
            } catch (_) {}
            send({ event: "sdk_client_login", module: module.name,
                   descriptor_fields: fields, descriptor_recovered: recovered,
                   license_chars: length, session_prefix_chars: prefixLength, time: Date.now() });
        }
    });
}

function channelCallbackHook(module, rva) {
    Interceptor.attach(module.base.add(rva), {
        onEnter(args) {
            const callback = args[1], key = callback.toString();
            if (callback.isNull() || installedCallbacks.has(key)) return;
            const range = Process.findRangeByAddress(callback);
            if (range === null || !range.protection.includes("x")) return;
            try {
                // Verified dispatcher 0x8a90: id, label, bytes, u32 size;
                // additional callback arguments are left untouched.
                rawBufferHook(module, callback, "ortc_channel_receive",
                              { dataIndex: 2, lengthIndex: 3, channelIndex: 1,
                                minimum: 1, direction: "channel_input" });
                installedCallbacks.add(key);
                Interceptor.flush();
            } catch (_) {
                send({ event: "hook_error", module: module.name, operation: "ortc_channel_receive" });
            }
        }
    });
}

function registerBufferHook(module, rva, operation, dataRegister, lengthRegister, contextRegister) {
    Interceptor.attach(module.base.add(rva), {
        onEnter() {
            // Read the CPU context; never overwrite Frida's reserved property.
            const registers = this.context;
            const data = registers[dataRegister], size = registers[lengthRegister];
            if (data.isNull() || size.compare(ptr(MAX_BUFFER)) > 0) return;
            const length = size.toUInt32();
            if (length < 8) return;
            if (!allowSample(operation, length)) return;
            try {
                sample(module.name, operation, data.readByteArray(length),
                       { direction: "business_output", length,
                         context: registers[contextRegister].toString(), hook_kind: "instruction" });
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
        clientBootstrapHook(module, 0x156090);
        // CMainSvrClient's 20-byte SDK dispatcher: this, raw bytes, u32 size.
        rawBufferHook(module, 0x15a3c0, "sdk_dispatch_buffer",
                      { minimum: 20, framing: "sdk20", direction: "sdk_input" });
    } else if (name.toLowerCase() === "slsdk.dll") {
        Interceptor.attach(module.base.add(0x4abc50), {
            onEnter(args) {
                // Record structure, never the license values.
                let fields = [], kind = "unreadable", length = 0;
                try {
                    const license = readBoundedUtf8(args[2], 16384);
                    kind = "opaque";
                    length = license.length;
                    try {
                        const value = JSON.parse(license);
                        if (value !== null && typeof value === "object") {
                            kind = "json";
                            fields = Object.keys(value);
                        }
                    } catch (_) {}
                } catch (_) {}
                send({ event: "sdk_login", module: module.name, license_fields: fields,
                       license_kind: kind, license_length: length, time: Date.now() });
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
                if (length < 0 || length > 4096) return;
                try {
                    sample(module.name, "session_send_data", args[2].readByteArray(length),
                           { session: args[1].toInt32(), length });
                } catch (_) {}
            }
        });
        Interceptor.attach(module.base.add(0x4ac260), {
            onEnter(args) {
                this.sessionId = args[1].toInt32();
                this.dataOutput = args[2];
                this.dataCapacity = args[3].toInt32();
            },
            onLeave(result) {
                const length = result.toInt32();
                if (length <= 0 || length > this.dataCapacity || length > 4096) return;
                try {
                    sample(module.name, "session_recv_data", this.dataOutput.readByteArray(length),
                           { session: this.sessionId, direction: "receive_output", length });
                } catch (_) {}
            }
        });
    } else if (name.toLowerCase() === "sl-client-desktop.dll") {
        rawBufferHook(module, 0x102480, "desktop_dispatch");
        rawBufferHook(module, 0x13ac20, "desktop_monitor_data");
        // After the existing getter calls and display-tag updates in 0x13fe30:
        // RBP = buffer data, EAX = full u32 size, RSI = desktop object.
        registerBufferHook(module, 0x13fe9f, "desktop_send_buffer", "rbp", "rax", "rsi");
    } else if (name.toLowerCase() === "sl-client-ortc.dll") {
        // Exported C ABI: connection id, label, data, u32 length.
        rawBufferHook(module, 0x5b40, "ortc_channel_send",
                      { dataIndex: 2, lengthIndex: 3, channelIndex: 1,
                        minimum: 1, direction: "channel_output" });
        channelCallbackHook(module, 0x5a70);
    } else return false;
    installed.add(name.toLowerCase());
    return true;
}

rpc.exports = {
    inspectModules() {
        return Process.enumerateModules().filter(m => PROFILE_MODULES.has(m.name.toLowerCase())).map(m =>
            ({ name: m.name, path: m.path, size: m.size }));
    },
    install
};

Process.attachModuleObserver({
    onAdded(module) {
        if (PROFILE_MODULES.has(module.name.toLowerCase())) {
            send({ event: "module", name: module.name, path: module.path, size: module.size });
        }
    }
});
