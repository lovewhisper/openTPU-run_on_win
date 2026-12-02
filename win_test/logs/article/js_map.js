(()=>{
  const b=[...document.querySelectorAll(".ProseMirror")].pop();
  const rows=[];
  let idx=0;
  const walk=(n)=>{
    for(const c of n.childNodes){
      if(c.nodeType===1 && c.tagName==="IMG"){
        idx++;
        rows.push({k:"IMG"+idx, cls:(c.className||"").slice(0,42), src:(c.getAttribute("src")||"").slice(0,55)});
      } else if(c.nodeType===1 && c.querySelector && c.querySelector("img")){
        walk(c);
      } else {
        const t=(c.textContent||"").replace(/\s+/g," ").trim();
        if(t) rows.push({k:"T", v:t.slice(0,46)});
      }
    }
  };
  walk(b);
  return JSON.stringify({total:idx, rows:rows.slice(0,60)}, null, 1);
})()
