(async()=>{
  const r=await fetch("http://127.0.0.1:8766/article_final.html");
  const t=await r.text();
  const i=t.indexOf("WXBODY-START"), j=t.indexOf("WXBODY-END");
  const html=t.slice(t.indexOf("-->",i)+3, t.lastIndexOf("<!--",j)).trim();
  const doc=new DOMParser().parseFromString(html,"text/html");
  const root=doc.body.firstElementChild;
  const parts=[];
  [...root.childNodes].forEach(n=>{
    if(n.nodeType===1) parts.push(n.outerHTML);
    else if(n.nodeType===3 && n.textContent.trim()) parts.push("<p>"+n.textContent.trim()+"</p>");
  });
  const b=[...document.querySelectorAll(".ProseMirror")].pop();
  b.focus();
  const sel=window.getSelection();
  const rg=document.createRange();
  rg.selectNodeContents(b);
  sel.removeAllRanges(); sel.addRange(rg);
  document.execCommand("insertHTML", false, parts[0]);
  await new Promise(x=>setTimeout(x,250));
  for(let k=1;k<parts.length;k++){
    document.execCommand("insertHTML", false, parts[k]);
    await new Promise(x=>setTimeout(x, k%10===0?150:50));
  }
  await new Promise(x=>setTimeout(x,400));
  const hs=b.querySelectorAll("h1,h2,h3,h4").length;
  const ps=b.querySelectorAll("p").length;
  const imgs=[...b.querySelectorAll("img")].filter(x=>(x.getAttribute("src")||"").includes("qpic")).length;
  const strongs=b.querySelectorAll("strong,b").length;
  return JSON.stringify({parts:parts.length, hs, ps, imgs, strongs, txtLen:(b.innerText||"").length});
})()
