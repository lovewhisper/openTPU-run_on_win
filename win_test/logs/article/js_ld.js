(()=>{
  const im=[...document.querySelectorAll("img")];
  return JSON.stringify({n:im.length, ok:im.map(x=>({w:x.naturalWidth,h:x.naturalHeight})).filter(o=>o.w>0).length,
    detail:im.map(x=>x.naturalWidth+"x"+x.naturalHeight)});
})()
