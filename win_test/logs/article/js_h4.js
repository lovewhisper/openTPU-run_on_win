(()=>{
  const b=[...document.querySelectorAll(".ProseMirror")].pop();
  const all=[...b.querySelectorAll("p,h1,h2,h3,h4,h5,section,div,span,strong,b")];
  const out=[];
  all.forEach(c=>{
    const t=(c.innerText||"").trim();
    if(!t||t.length>60) return;
    if(!/^(一、|二、|三、|四、|五、)/.test(t)) return;
    const cs=getComputedStyle(c);
    const disp=cs.display;
    if(disp==="inline") return;
    out.push({tag:c.tagName, d:disp, kids:c.children.length, txt:t.slice(0,30).replace(/\n/g,"|"),
      fs:cs.fontSize, fw:cs.fontWeight, mT:cs.marginTop, mB:cs.marginBottom});
  });
  // 只保留最内层块（同文本嵌套时取最深）
  const deep=out.filter(o=>!out.some(p=>p!==o&&p.txt.startsWith(o.txt.slice(0,8))&&p.kids<o.kids));
  return JSON.stringify(deep.slice(0,15), null, 1);
})()
