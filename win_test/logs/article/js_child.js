(()=>{
  const b=[...document.querySelectorAll(".ProseMirror")].pop();
  const sec=b.querySelector("section")||b.children[0];
  const kids=[...sec.children];
  return JSON.stringify({n:kids.length, kids:kids.slice(0,40).map((k,i)=>({
    i, tag:k.tagName, txt:(k.textContent||"").trim().slice(0,24).replace(/\n/g,"|"),
    imgs:k.querySelectorAll("img").length, cls:String(k.className).slice(0,18)}))}, null, 1);
})()
