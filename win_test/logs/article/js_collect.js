(()=>{
  const b=[...document.querySelectorAll(".ProseMirror")].pop();
  const im=[...b.querySelectorAll("img")].filter(x=>(x.getAttribute("src")||"").includes("qpic"));
  return JSON.stringify(im.map(x=>x.getAttribute("src")));
})()
