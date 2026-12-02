(()=>{
  const b=[...document.querySelectorAll(".ProseMirror")].pop();
  const sp=b.querySelector("section>span")||b.querySelector("span");
  const kids=[...sp.children];
  const tags={};
  kids.forEach(k=>{tags[k.tagName]=(tags[k.tagName]||0)+1});
  return JSON.stringify({n:kids.length, tags, sample:kids.slice(0,25).map((k,i)=>({
    i, tag:k.tagName, txt:(k.textContent||"").trim().slice(0,22).replace(/\n/g,"|"), im:k.querySelectorAll("img").length}))}, null, 1);
})()
