(()=>{
  const t=document.querySelector("input.edui-wx-input");
  if(!t) return "none";
  const p=t.closest(".edui-box");
  let chain=[]; let e=t.parentElement;
  for(let i=0;i<4&&e;i++){chain.push(e.tagName+"."+(e.className||"").toString().slice(0,30));e=e.parentElement}
  return JSON.stringify({ph:t.placeholder||t.getAttribute("placeholder"), val:(t.value||"").slice(0,30),
    vis:!!(t.offsetWidth||t.offsetHeight), rect:(r=>({x:Math.round(r.x),y:Math.round(r.y),w:Math.round(r.width),h:Math.round(r.height)}))(t.getBoundingClientRect()),
    chain});
})()
