(()=>{
  const b=[...document.querySelectorAll(".ProseMirror")].pop();
  const all=[...b.querySelectorAll("*")];
  const out=[];
  all.forEach(c=>{
    if(c.children.length>2) return;              // 只看接近叶子的块
    const t=(c.innerText||"").trim();
    if(!t||t.length>50) return;
    if(!/^[一二三四五]、|^openTPU 拆解/.test(t)) return;
    if(out.some(o=>o.txt.startsWith(t.slice(0,6)))) return;  // 去重父级
    const cs=getComputedStyle(c);
    out.push({tag:c.tagName, txt:t.slice(0,34).replace(/\n/g,"|"),
      fs:cs.fontSize, fw:cs.fontWeight, color:cs.color.slice(0,24),
      mT:cs.marginTop, mB:cs.marginBottom});
  });
  return JSON.stringify(out, null, 1);
})()
