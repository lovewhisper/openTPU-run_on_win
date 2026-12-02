(()=>{
  const out=[];
  document.querySelectorAll("*").forEach(e=>{
    const b=getComputedStyle(e).backgroundImage||"";
    if(b.includes("qpic")||b.includes("mmbiz")) out.push({tag:e.tagName, cls:(e.className||"").toString().slice(0,40), bg:b.slice(4,-1).slice(0,300)});
  });
  const txt=[...document.querySelectorAll("li,.item,.material_item,[class*=item]")].slice(0,30)
    .map(e=>({c:(e.className||"").toString().slice(0,40), t:(e.innerText||"").replace(/\s+/g," ").slice(0,50)}));
  return JSON.stringify({bg:out.slice(0,20), items:txt.slice(0,20)}, null, 1);
})()
