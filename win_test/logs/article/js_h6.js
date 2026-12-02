(()=>{
  const b=[...document.querySelectorAll(".ProseMirror")].pop();
  let hit=null;
  const all=[...b.querySelectorAll("*")];
  for(const e of all){
    const t=(e.textContent||"");
    if(t.includes("先看这块卡")&&(!hit||hit.contains(e))) hit=e;
  }
  if(!hit) return "not found";
  // hit 是最内层包含者
  const chain=[];
  let n=hit;
  for(let i=0;i<5&&n&&n!==b;i++){
    const cs=getComputedStyle(n);
    chain.push({tag:n.tagName, cls:String(n.className).slice(0,30),
      txt:(n.textContent||"").trim().slice(0,40).replace(/\n/g,"|"),
      fs:cs.fontSize, fw:cs.fontWeight, color:cs.color.slice(0,20)});
    n=n.parentElement;
  }
  return JSON.stringify(chain, null, 1);
})()
