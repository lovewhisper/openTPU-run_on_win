(()=>{
  const b=[...document.querySelectorAll(".ProseMirror")].pop();
  const hits=[...b.querySelectorAll("p,section,h1,h2,h3,h4")].filter(e=>{
    const t=(e.textContent||"").replace(/\s+/g,"");
    return /^(一、|二、|三、|四、|五、)/.test(t) && t.length<60;
  });
  // 取最内层（没有子块再匹配）
  const inner=hits.filter(e=>!hits.some(x=>x!==e&&e.contains(x)));
  return JSON.stringify(inner.map(e=>{
    const cs=getComputedStyle(e);
    return {tag:e.tagName, txt:(e.textContent||"").trim().slice(0,26),
      fs:cs.fontSize, fw:cs.fontWeight, color:cs.color.slice(0,20),
      bg:cs.backgroundColor, mT:cs.marginTop, mB:cs.marginBottom, pad:cs.padding,
      border:cs.borderTop.slice(0,20), lh:cs.lineHeight};
  }), null, 1);
})()
