(()=>{
  const f=[...document.querySelectorAll("input[type=file]")];
  return JSON.stringify(f.map((x,i)=>({i, name:x.name, id:x.id, acc:x.accept, cls:(x.className||"").slice(0,50),
    vis:!!(x.offsetWidth||x.offsetHeight), inIframe:false})), null, 1);
})()
