(()=>{
  const eds=[...document.querySelectorAll(".ProseMirror")];
  const out=eds.map((b,i)=>{
    const im=[...b.querySelectorAll("img")];
    return {i, len:(b.innerText||"").length, imgs:im.length,
      srcs:im.slice(0,12).map(x=>(x.getAttribute("src")||x.getAttribute("data-src")||"").slice(0,70)),
      cls:im.slice(0,3).map(x=>x.className)};
  });
  return JSON.stringify({url:location.href.slice(0,120), n:eds.length, out});
})()
