(()=>{
  const b=[...document.querySelectorAll(".ProseMirror")].pop();
  const r=b.getBoundingClientRect();
  const out={editorW:Math.round(r.width), sections:[]};
  // 统计各类型节点
  const stats={};
  const kids=[...b.children];
  kids.forEach(k=>{
    const tag=k.tagName + (k.className?("."+String(k.className).split(" ")[0]):"");
    stats[tag]=(stats[tag]||0)+1;
  });
  out.topLevel=stats;
  // 图片检查
  const imgs=[...b.querySelectorAll("img")].filter(i=>(i.getAttribute("src")||"").includes("qpic"));
  out.imgs=imgs.map(i=>{
    const rc=i.getBoundingClientRect();
    return {w:Math.round(rc.width), natural:i.naturalWidth,
      parent:(i.parentElement.className||i.parentElement.tagName).toString().slice(0,26),
      textAlign:getComputedStyle(i.parentElement).textAlign,
      margin:getComputedStyle(i.closest("p,section,figure")||i.parentElement).margin};
  });
  // 标题检查
  const heads=[...b.querySelectorAll("h1,h2,h3,h4,section[data-role],p")].filter(h=>{
    const fs=parseFloat(getComputedStyle(h).fontSize);
    return fs>=19 && (h.innerText||"").trim().length>3 && h.innerText.trim().length<40;
  });
  out.heads=heads.map(h=>({tag:h.tagName, txt:(h.innerText||"").trim().slice(0,26),
    fs:getComputedStyle(h).fontSize, w:getComputedStyle(h).fontWeight,
    color:getComputedStyle(h).color, align:getComputedStyle(h).textAlign,
    margin:getComputedStyle(h).margin.replace(/ /g,"")}));
  return JSON.stringify(out, null, 1);
})()
