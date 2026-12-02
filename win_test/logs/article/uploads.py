import subprocess, json, time, pathlib, sys

HERE = pathlib.Path(".").resolve()
JS_TPL = '''(async()=>{
  const K=0, NAME=%s;
  const b=[...document.querySelectorAll(".ProseMirror")].pop();
  const holes=[...b.querySelectorAll("img")].filter(x=>x.className.includes("ProseMirror-separator"));
  const t=holes[K];
  if(!t) return JSON.stringify({ok:false, why:"no hole"});
  b.focus();
  const r=document.createRange(); r.setStartBefore(t); r.collapse(true);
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

COLLECT = '''(()=>{const b=[...document.querySelectorAll(".ProseMirror")].pop();
const im=[...b.querySelectorAll("img")].filter(x=>(x.getAttribute("src")||"").includes("qpic"));
return JSON.stringify(im.map(x=>x.getAttribute("src")));})()'''

def ev(js):
    pathlib.Path("js_tmp.js").write_text(js, encoding="utf-8")
    out = subprocess.run(["bash", "ev.sh", "js_tmp.js"], capture_output=True, text=True, timeout=180).stdout.strip()
    return out

def collect():
    o = ev(COLLECT)
    line = o.splitlines()[-1] if o else "[]"
    try:
        return json.loads(line)
    except Exception:
        return []

known = collect()
print("start known:", len(known), flush=True)
mapping = {}
# fig1 已知在已知列表里，通过上传时的先后判定：先占位，后面靠差集
names = ["shot1_devices.png","shot2_smi.png","shot3_memcal.png","shot4_selftest.png",
         "shot5_server.png","shot6_api.png","shot7_status.png"]
hist = list(known)
for nm in names:
    js = JS_TPL % ('"'+nm+'"')
    r = ev(js)
    print("inject", nm, r[:90], flush=True)
    newurl = None
    for _ in range(8):
        time.sleep(3)
        cur = collect()
        diff = [u for u in cur if u not in hist]
        if diff:
            newurl = diff[0]
            hist = cur
            break
    mapping[nm] = newurl
    print("  ->", (newurl or "")[-45:], "total", len(hist), flush=True)

pathlib.Path("url_map.json").write_text(json.dumps({"mapping":mapping,"all":hist}, indent=1), encoding="utf-8")
print("DONE", flush=True)
