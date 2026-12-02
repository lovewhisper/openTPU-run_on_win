(()=>{
  const b=[...document.querySelectorAll(".ProseMirror")].pop();
  const im=[...b.querySelectorAll("img")];
  return JSON.stringify(im.map(x=>(x.outerHTML||"").slice(0,200)), null, 1);
})()
