(()=>{
  const out=[];
  document.querySelectorAll("*").forEach(e=>{
    if(e.childElementCount===0){
      const t=(e.textContent||"").trim();
      if(t.includes("请在这里输入标题")||t.includes("请输入作者"))
        out.push({tag:e.tagName, cls:(e.className||"").toString().slice(0,50)});
    }
    const ph=e.getAttribute&&e.getAttribute("placeholder");
    if(ph&&ph.includes("标题")) out.push({tag:e.tagName+"_ph", cls:(e.className||"").toString().slice(0,50), ph});
    const dh=e.getAttribute&&e.getAttribute("data-placeholder");
    if(dh&&dh.includes("标题")) out.push({tag:e.tagName+"_dph", cls:(e.className||"").toString().slice(0,50), dh});
  });
  return JSON.stringify(out.slice(0,10));
})()
