(()=>{
  const im=[...document.querySelectorAll("img")];
  const out=im.map(x=>({s:(x.getAttribute("src")||"").slice(0,300), w:x.naturalWidth, h:x.naturalHeight,
    t:(x.getAttribute("title")||x.alt||"")}))
    .filter(o=>o.s.includes("qpic")||o.s.includes("mmbiz"));
  return JSON.stringify(out, null, 1);
})()
