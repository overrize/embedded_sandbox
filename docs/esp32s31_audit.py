"""RAM-only K01 regression. Run from repository root, with exclusive UART access."""
import hashlib, json, pathlib, re, statistics, subprocess, sys, tempfile, time, zlib
import serial

root = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))
from mdl.tools import mdl_proto as proto
from mdl.tools.harness.targets import get_target
from mdl.tools.harness.transport import parse_mdl_image

def require(ok, msg):
    if not ok:
        raise RuntimeError(str(msg))

def build(name, tmp, gcc):
    tool = get_target("esp32s31").toolchain
    obj, so, mdl = [tmp / (name + ext) for ext in (".o", ".so", ".mdl")]
    subprocess.run([gcc, *tool.cflags, "-Imdl/core", "-Imdl/host", "-Imdl/spec",
                    "-c", f"mdl/tests/modules/{name}/module.c", "-o", obj], check=True)
    subprocess.run([gcc, *tool.ldflags, obj, "-o", so], check=True)
    subprocess.run([sys.executable, "-B", "mdl/tools/packer.py", so, mdl, "--arch", "2"], check=True)
    image = mdl.read_bytes()
    m = parse_mdl_image(image)
    require((m["arch"],m["abi_ver"],m["name"],m["cmd_name"]) == (2,10,"k01_bench","k01"), m)
    record(build=name, sha256=hashlib.sha256(image).hexdigest(), manifest=m)
    return image,m["crc32"]

def record(**row):
    log.write(json.dumps(row,ensure_ascii=False)+"\n")
    log.flush()

def request(line=None, image=None):
    start = time.perf_counter()
    ser.write(proto.build_frame(proto.CMD_LOAD,image) if image else (line+"\r\n").encode())
    buf = bytearray()
    while time.perf_counter()-start < 3:
        buf.extend(ser.read(ser.in_waiting or 1))
        if image:
            frame = proto.parse_frame(buf)
            if frame:
                code, payload, end, lead = frame
                ms = round((time.perf_counter()-start)*1000,3)
                record(round=i,load_ms=ms,frame_hex=buf.hex())
                require(zlib.crc32(buf[len(lead)+4:end-4]) == int.from_bytes(buf[end-4:end],"little"),"response CRC")
                return code,payload,ms
        elif buf.endswith(b"> "):
            out = buf.decode(errors="replace")
            record(round=i,cmd=line,out=out)
            return out
    raise TimeoutError((line,buf[:100]))

def state():
    return json.loads(next(x for x in request("json").splitlines() if x.startswith("{")))

def slots(d):
    return {s["name"]:(s["state"],s["crc32"],s["text"]) for s in d["slots"] if s.get("name")}

def check(d):
    global last
    require(d["uptime_ms"] >= last and d["persist_bank"] == base["persist_bank"]
            and d["persisted_modules"] == base["persisted_modules"],"reset or persistence change")
    last = d["uptime_ms"]
    require({k:v for k,v in slots(d).items() if k!="k01_bench"} == slots(base),"neighbor changed")

if __name__ == "__main__":
    port, gcc, dest, rounds = sys.argv[1:]
    i = 0
    with open(dest,"x",encoding="utf8") as log, tempfile.TemporaryDirectory() as folder:
        record(commit=subprocess.check_output(["git","rev-parse","HEAD"],text=True).strip(),port=port,
               compiler=subprocess.check_output([gcc,"--version"],text=True).splitlines()[0])
        good, crc = build("k01_bench",pathlib.Path(folder),gcc)
        bad, _ = build("k01_fail_init",pathlib.Path(folder),gcc)
        ser = serial.Serial(None,921600,timeout=.004,write_timeout=2)
        ser.port,ser.dtr,ser.rts = port,False,False
        with ser:
            ser.reset_input_buffer()
            base=state()
            last=base["uptime_ms"]
            require((base["arch"],base["board"],base["abi"],base["build"]) ==
                    (2,2,10,"esp32s31-springboard-v2"),"Unexpected firmware")
            require("k01_bench" not in slots(base) and len(slots(base))<base["max_slots"]
                    and not any(s.get("cmd")=="k01" for s in base["slots"])
                    and not any(s["name"]=="k01_bench" for s in base["persisted_modules"]),"slot conflict")
            times=[]
            for i in range(1,int(rounds)+1):
                code,payload,ms=request(image=good)
                require(code==proto.RESP_OK,payload)
                try:
                    live=state()
                    check(live)
                    ident=slots(live)["k01_bench"]
                    require(ident[:2]==("RUNNING",crc),ident)
                    if i==1:
                        out=request("k01 100")
                        print(out)
                        require("trials=100 fail=0" in out and "runs=1" in out,out)
                        rc,msg,_=request(image=bad)
                        print(rc,msg)
                        require(rc==proto.RESP_ERROR and b"-42" in msg,msg)
                        rolled=state()
                        check(rolled)
                        require(slots(rolled)["k01_bench"]==ident,"rollback identity")
                        out=request("k01 100")
                        print(out)
                        require("trials=100 fail=0" in out and "runs=2" in out,out)
                finally:
                    require("unload ok" in request("unload k01_bench"),"cleanup")
                end=state()
                check(end)
                require(slots(end)==slots(base),"residue")
                times.append(ms)
            delta={k:v["free_bytes"]-base["memory_regions"][k]["free_bytes"] for k,v in end["memory_regions"].items()}
            summary=dict(rounds=i,median_ms=statistics.median(times),p95_ms=sorted(times)[(95*i-1)//100],
                         free_delta=delta,heartbeat=[d["heartbeat_1khz"] for d in (base,end)])
            print(summary)
            record(summary=summary)
