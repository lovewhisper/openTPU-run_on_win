import subprocess, json, time, pathlib, re, shutil

BSK = shutil.which("bsk") or r"C:/Users/zhaozhk/.local/bin/bsk"
SID = "lmlh"

def run(*args, timeout=180):
    p = subprocess.run([BSK]+list(args), capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=timeout)
    return (p.stdout or "") + (p.stderr or "")

def ctx():
    for _ in range(6):
        run("cooperate","wait","--session",SID)
        time.sleep(0.6)
        o = run("cooperate","sync","--session",SID,"--json")
        m = re.search(r'"context_id"\s*:\s*"([^"]+)"', o)
        if m: return m.group(1)
        time.sleep(1.5)
    return None

def ev(js):
    for _ in range(4):
        c = ctx()
        if not c: continue
        o = run("evaluate","--session",SID,"--context",c,js)
        if "cooperate" in o or "shared page control" in o:
            time.sleep(2); continue
        return o.strip()
    return o.strip() if 'o' in dir() else ""

COLLECT = ('(()=>{const b=[...document.querySelectorAll(".ProseMirror")].pop();'
 'const im=[...b.querySelectorAll("img")].filter(x=>(x.getAttribute("src")||"").includes("qpic"));'
 'return JSON.stringify(im.map(x=>x.getAttribute("src")));})()')

INJECT = '''(async()=>{
  const NAME="%s";
  const b=[...document.querySelectorAll(".ProseMirror")].pop();
  const holes=[...b.querySelectorAll("img")].filter(x=>x.className.includes("ProseMirror-separator"));
  if(!holes.length) return JSON.stringify({ok:false, why:"no hole"});
  b.focus();
  const r=document.createRange(); r.setStartBefore(holes[0]); r.collapse(true);
  const s=window.getSelection(); s.removeAllRanges(); s.addRange(r);
  const res=await fetch("http://127.0.0.1:8766/"+NAME);
  const bl=await res.blob();
  const f=new File([bl],NAME,{type:"image/png"});
  const dt=new DataTransfer(); dt.items.add(f);
  const inp=document.querySelector("input[type=file]");
  inp.files=dt.files;
  inp.dispatchEvent(new Event("input",{bubbles:true}));
  inp.dispatchEvent(new Event("change",{bubbles:true}));
  return JSON.stringify({ok:true, NAME:NAME, holes:holes.length});
})()'''

def collect():
    o = ev(COLLECT)
    line = [l for l in o.splitlines() if l.strip().startswith("[")]
    if not line: return []
    try: return json.loads(line[-1])
    except Exception: return []

hist = collect()
print("start:", len(hist), flush=True)
mapping = {}
names = ["shot1_devices.png","shot2_smi.png","shot3_memcal.png","shot4_selftest.png",
         "shot5_server.png","shot6_api.png","shot7_status.png"]
for nm in names:
    r = ev(INJECT % nm)
    print("inject", nm, r[:80], flush=True)
    new = None
    for _ in range(10):
        time.sleep(3)
        cur = collect()
        d = [u for u in cur if u not in hist]
        if d:
            new = d[0]; hist = cur; break
    mapping[nm] = new
    print("   ->", (new or "FAIL")[-42:], "n=", len(hist), flush=True)

pathlib.Path("url_map.json").write_text(json.dumps({"mapping":mapping,"all":hist}, indent=1), encoding="utf-8")
print("DONE", flush=True)
