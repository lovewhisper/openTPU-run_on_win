(()=>{
  const btns=[...document.querySelectorAll("button,a,div,span")].filter(b=>{
    const t=(b.innerText||"").trim();
    return t==="保存为草稿" && b.offsetParent!==null && b.clientWidth>0;
  });
  return JSON.stringify(btns.map((b,i)=>({i, tag:b.tagName, txt:(b.innerText||"").trim(),
    cls:String(b.className).slice(0,44)})));
})()
