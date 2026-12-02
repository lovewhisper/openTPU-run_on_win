(()=>{
  const s=window.getSelection();
  const b=[...document.querySelectorAll(".ProseMirror")].pop();
  const ae=document.activeElement;
  return JSON.stringify({sel:s.toString().length, ranges:s.rangeCount,
    collapsed:s.isCollapsed, focusInEditor: b.contains(s.anchorNode), ae:(ae.className||ae.tagName||"").toString().slice(0,40),
    bodyLen:(b.innerText||"").length, imgs:b.querySelectorAll("img").length});
})()
