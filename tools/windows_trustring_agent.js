"use strict";

// Passive, version-pinned NDSF observations. Only shapes leave this agent.
// Never send account strings, private/public key bytes or signature values.
let installed = false;
let sequence = 0;
const MAX_STRING = 65536;
const MAX_EVENTS = 1000;
const KNOWN = new Set(["auth", "deviceId", "deviceType", "pk", "timestamp", "sign",
    "keyId", "ownerId", "version", "list"]);

function emit(event, details) {
    if (sequence >= MAX_EVENTS) return;
    send({event: event, sequence: ++sequence, ...details});
}
function length(pointer) {
    const value = pointer.readU64().toNumber();
    if (!Number.isSafeInteger(value) || value < 0 || value > MAX_STRING) throw new Error("length budget");
    return value;
}
function str(pointer, count) {
    if (count === 0) return "";
    if (pointer.isNull() || count > MAX_STRING) throw new Error("string budget");
    return pointer.readUtf8String(count);
}
function rustString(pointer) {
    const count = length(pointer.add(16));
    return {text: str(pointer.add(8).readPointer(), count), bytes: count};
}
function decodedBase64(value) {
    if (value.length > 4096 || !/^[A-Za-z0-9+/]*={0,2}$/.test(value) || value.length % 4 !== 0) return null;
    const alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    const out = [];
    let bits = 0, acc = 0;
    for (const char of value) {
        if (char === "=") break;
        acc = (acc << 6) | alphabet.indexOf(char);
        bits += 6;
        if (bits >= 8) { bits -= 8; out.push((acc >> bits) & 255); }
    }
    return out;
}
function shape(name, value, count) {
    const result = {name: KNOWN.has(name) ? name : "unknown", bytes: count,
        decimal: /^-?[0-9]+$/.test(value), base64: false};
    if (name === "deviceId" || name === "keyId") {
        result.prefix = value.startsWith("0_") ? "0_" : value.startsWith("1_") ? "1_" : "none";
        const suffix = result.prefix === "none" ? value : value.slice(2);
        result.hex = /^[0-9a-fA-F]+$/.test(suffix);
        result.lowercase = suffix === suffix.toLowerCase();
    }
    if (name === "deviceType") result.enum = ["0", "1", "2", "3"].includes(value) ? value : "unknown";
    if (name === "auth") result.json_object = value.startsWith("{");
    if (name === "pk" || name === "sign") {
        const decoded = decodedBase64(value);
        result.base64 = decoded !== null;
        if (decoded !== null) {
            result.decoded_bytes = decoded.length;
            result.der_sequence = decoded[0] === 0x30;
            result.uncompressed_point = decoded[0] === 4;
        }
    }
    return result;
}
function utf8Length(value) {
    let count = 0;
    for (const char of value) { const cp = char.codePointAt(0); count += cp < 128 ? 1 : cp < 2048 ? 2 : cp < 65536 ? 3 : 4; }
    return count;
}
function canonicalShape(value) {
    const fields = [];
    let unknown = 0;
    for (const part of value.split("&")) {
        const index = part.indexOf("=");
        const name = index < 0 ? "unknown" : part.slice(0, index);
        if (!KNOWN.has(name)) { unknown++; continue; }
        const text = part.slice(index + 1);
        fields.push(shape(name, text, utf8Length(text)));
        if (fields.length >= 16) break;
    }
    return {fields: fields, unknown_fields: unknown};
}
function success(pointer) { return pointer.readU64().toString(16) === "8000000000000023"; }
function mainModule() { return Process.enumerateModules()[0]; }
function attach(module, name, rva, callbacks) {
    try {
        Interceptor.attach(module.base.add(rva), callbacks);
        emit("hook_installed", {hook: name});
        return true;
    } catch (_) { emit("hook_install_failed", {hook: name}); return false; }
}
function requestHook(kind, join) {
    return {onEnter(args) {
        try {
            const future = args[1], body = future.readPointer();
            const fields = [];
            const specs = join ? [["auth", 8, 16], ["deviceId", 32, 40], ["deviceType", 56, 64],
                ["pk", 80, 88], ["sign", 104, 112]] : [["auth", 8, 16]];
            for (const [name, ptrOffset, lenOffset] of specs) {
                const count = length(body.add(lenOffset));
                fields.push(shape(name, str(body.add(ptrOffset).readPointer(), count), count));
            }
            const timestamp = body.add(join ? 120 : 24).readS64().toString();
            fields.push(shape("timestamp", timestamp, timestamp.length));
            emit("request_shape", {hook: kind, poll_state: future.add(0x90).readU8(), fields: fields});
        } catch (_) { emit("read_failed", {hook: kind}); }
    }};
}
rpc.exports = {
    inspectProfile() {
        const module = mainModule();
        return {name: module.name.toLowerCase(), path: module.path, platform: Process.platform, architecture: Process.arch};
    },
    install() {
        if (installed) return true;
        const module = mainModule();
        if (module.name.toLowerCase() !== "devicespace.exe" || Process.platform !== "windows" || Process.arch !== "x64") return false;
        let count = 0;
        count += attach(module, "public_key_request", 0xaa4071, requestHook("public_key_request", true));
        count += attach(module, "key_list_request", 0xaa5665, requestHook("key_list_request", false));
        count += attach(module, "signing_input", 0xaa1c3a, {
            onEnter(args) {
                this.output = args[0];
                try {
                    const input = rustString(args[2]);
                    // Inspect only the private buffer length, never its contents.
                    emit("signing_shape", {hook: "signing_input", private_bytes: length(args[1].add(16)),
                        input_bytes: input.bytes, ...canonicalShape(input.text)});
                } catch (_) { emit("read_failed", {hook: "signing_input"}); }
            },
            onLeave() {
                try {
                    const ok = success(this.output);
                    const result = {hook: "signing_output", success: ok};
                    if (ok) {
                        result.signature_bytes = length(this.output.add(24));
                        result.der_sequence = this.output.add(16).readPointer().readU8() === 0x30;
                    }
                    emit("signing_result", result);
                } catch (_) { emit("read_failed", {hook: "signing_output"}); }
            }
        });
        count += attach(module, "common_response", 0xa7b4a0, {onEnter(args) {
            try {
                const bytes = Number(args[2].toString());
                const value = JSON.parse(str(args[1], bytes));
                const result = {hook: "common_response", success: value.success === true,
                    has_success: typeof value.success === "boolean", data_kind: value.data === null ? "null" : typeof value.data};
                if (value.error && Number.isInteger(value.error.code)) result.error_code = value.error.code;
                if (value.data && typeof value.data === "object") {
                    result.has_version = typeof value.data.version === "string";
                    result.has_sign = typeof value.data.sign === "string";
                }
                emit("response_shape", result);
            } catch (_) { emit("read_failed", {hook: "common_response"}); }
        }});
        count += attach(module, "registration_verification", 0xac13cc, {onEnter(args) {
            try {
                const device = this.context.rsp.add(0x28).readPointer();
                const bytes = length(this.context.rsp.add(0x30));
                emit("verification_shape", {hook: "registration_verification",
                    fields: [shape("keyId", str(device, bytes), bytes), shape("pk", str(args[2], Number(args[3].toString())), Number(args[3].toString()))]});
            } catch (_) { emit("read_failed", {hook: "registration_verification"}); }
        }});
        installed = count > 0;
        return installed;
    }
};
