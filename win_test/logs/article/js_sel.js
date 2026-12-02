(()=>{
  const b=[...document.querySelectorAll(".ProseMirror")].pop();
  b.focus();
  const img=b.querySelector("img.js_insertlocalimg");
  if(!img) return JSON.stringify({ok:false, why:"no img"});
  const r=document.createRange(); r.selectNode(img);
  const s=window.getSelection(); s.removeAllRanges(); s.addRange(r);
  return JSON.stringify({ok:true, collapsed:s.isCollapsed, txt:(s.toString()||"").slice(0,20)});
})()
