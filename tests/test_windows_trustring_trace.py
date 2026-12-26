import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from build_windows_trustring_trace import build, NAMES
from trace_windows_trustring import main, safe_event


class TrustRingRecorderTests(unittest.TestCase):
    def test_shape_filter_never_serializes_supplied_secret_values(self):
        value = {"event": "request_shape", "hook": "public_key_request", "token": "secret-token",
                 "fields": [{"name": "auth", "bytes": 12, "value": "secret-token"},
                            {"name": "deviceId", "bytes": 14, "prefix": "0_", "value": "private-device"}]}
        result = safe_event(value)
        self.assertEqual(result["fields"][0], {"name": "auth", "bytes": 12})
        self.assertNotIn("secret-token", json.dumps(result))
        self.assertNotIn("private-device", json.dumps(result))
        value["fields"][0]["name"] = "secret-token"
        self.assertIsNone(safe_event(value))

    def test_response_filter_keeps_codes_and_rejects_unbounded_fields(self):
        result = safe_event({"event": "response_shape", "hook": "common_response", "success": False,
                             "error_code": 500, "message": "private-response", "data_kind": "string"})
        self.assertEqual(result["error_code"], 500)
        self.assertNotIn("private-response", json.dumps(result))
        self.assertIsNone(safe_event({"event": "signing_shape", "hook": "signing_input",
                                     "fields": [{"name": "auth", "bytes": 65537}]}))

    def test_linux_rejection_creates_no_recording_directory(self):
        with tempfile.TemporaryDirectory() as directory, patch("trace_windows_trustring.sys.platform", "linux"):
            output = Path(directory) / "trace"
            with self.assertRaises(SystemExit):
                main(["--output", str(output)])
            self.assertFalse(output.exists())

    def test_package_python_and_chinese_instructions_are_windows_compatible(self):
        with tempfile.TemporaryDirectory() as directory:
            with zipfile.ZipFile(build(Path(directory) / "trace.zip")) as archive:
                self.assertEqual(set(archive.namelist()), set(NAMES) | {"LICENSE", "使用说明.txt"})
                for name in NAMES:
                    data = archive.read(name)
                    if name.endswith(".py"):
                        compile(data, name, "exec")
                    elif name.endswith(".ps1"):
                        self.assertIn("NAT", data.decode("gbk"))
                self.assertIn("不保存", archive.read("使用说明.txt").decode("gbk"))

    def test_agent_reports_native_body_and_signing_shapes_without_values(self):
        agent = Path(__file__).resolve().parents[1] / "tools/windows_trustring_agent.js"
        script = r'''
const fs = require("node:fs"), vm = require("node:vm"), assert = require("node:assert/strict");
const memory = new Map(), hooks = new Map(), events = [];
class Pointer {
 constructor(value) { this.value = value; }
 add(value) { return new Pointer(this.value + value); }
 isNull() { return this.value === 0; }
 toString() { return "0x" + this.value.toString(16); }
 readPointer() { return new Pointer(Number(memory.get(this.value))); }
 readU64() { const n = BigInt(memory.get(this.value)); return {toNumber:()=>Number(n),toString:radix=>n.toString(radix)}; }
 readS64() { return this.readU64(); }
 readU8() { return Number(memory.get(this.value)); }
 readUtf8String(count) { return memory.get(this.value).slice(0,count); }
}
let address=0x10000;
function text(value) { const p=new Pointer(address); address+=0x10000; memory.set(p.value,value);return p; }
function field(body, ptr, len, value) {const p=text(value);memory.set(body.value+ptr,p.value);memory.set(body.value+len,Buffer.byteLength(value));}
const context={Process:{platform:"windows",arch:"x64",enumerateModules:()=>[{name:"devicespace.exe",path:"C:/official/devicespace.exe",base:new Pointer(0x140000000)}]},
 Interceptor:{attach:(pointer,callbacks)=>hooks.set(pointer.value,callbacks)},send:value=>events.push(value),rpc:{exports:{}}};
vm.createContext(context);vm.runInContext(fs.readFileSync(process.argv[1],"utf8"),context);
assert.equal(context.rpc.exports.install(),true);assert.equal(hooks.size,7);
const body=new Pointer(0x1000),future=new Pointer(0x2000);memory.set(future.value,0xdead);memory.set(future.value+0x48,body.value);memory.set(future.value+0x90,0);
field(future,0x38,0x40,"https://crypto-dsf-cn.allawntech.com/publicKey/accessToken");
field(body,8,16,"SECRET-TOKEN");field(body,32,40,"001122334455");field(body,56,64,"0");field(body,80,88,Buffer.from([0x30,1,2]).toString("base64"));
field(body,104,112,Buffer.from([0x30,3,4]).toString("base64"));memory.set(body.value+120,1798290000123n);
hooks.get(0x140000000+0xaa4071).onEnter([new Pointer(0),future]);
const event=events.find(x=>x.event==="request_shape");assert.equal(event.fields.length,6);assert.equal(event.fields[1].prefix,"none");assert.equal(event.fields[3].der_sequence,true);
assert.equal(event.endpoint_host,"crypto-dsf-cn.allawntech.com");assert.equal(event.endpoint_path,"/publicKey/accessToken");
const input="auth=SECRET-TOKEN&deviceId=001122334455&deviceType=0&pk=MAEC&timestamp=1798290000123";
context.emit("signing_shape",{hook:"signing_input",...context.canonicalShape(input)});
const raw=text(JSON.stringify({success:false,error:{code:500,message:"SECRET-TOKEN"},traceId:"PRIVATE-TRACE"}));
hooks.get(0x140000000+0xa7b4a0).onEnter([new Pointer(0),raw,new Pointer(Buffer.byteLength(memory.get(raw.value)))]);
assert.equal(events.find(x=>x.event==="response_shape").error_code,500);
for(const value of ["SECRET-TOKEN","001122334455","PRIVATE-TRACE"]){assert.equal(JSON.stringify(events).includes(value),false);}
process.stdout.write(JSON.stringify({samples:events.length,raw_values_saved:false}));
'''
        result = subprocess.run(["node", "-e", script, str(agent)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(json.loads(result.stdout)["raw_values_saved"])


if __name__ == "__main__":
    unittest.main()
