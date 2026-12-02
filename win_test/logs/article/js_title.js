(()=>{
  const cands=[...document.querySelectorAll("textarea,input[type=text],[contenteditable=true]")];
  return JSON.stringify(cands.map((x,i)=>({i, tag:x.tagName, cls:(x.className||"").toString().slice(0,44),
    ph:x.getAttribute("placeholder")||"", vis:!!(x.offsetWidth||x.offsetHeight)})), null, 1);
})()
