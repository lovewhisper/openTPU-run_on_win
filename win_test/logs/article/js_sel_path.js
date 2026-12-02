(()=>{
  const btn=[...document.querySelectorAll("button")].find(b=>(b.innerText||"").trim()==="保存为草稿"&&b.clientWidth>0);
  if(!btn) return "no btn";
  const path=[];
  let n=btn;
  for(let i=0;i<5&&n&&n!==document.body;i++){
    let seg=n.tagName.toLowerCase();
    if(n.id) seg+="#"+n.id;
    else{const sibs=[...n.parentElement.children].filter(x=>x.tagName===n.tagName);if(sibs.length>1)seg+=":nth-of-type("+(sibs.indexOf(n)+1)+")";}
    path.unshift(seg); n=n.parentElement;
  }
  return path.join(">");
})()
