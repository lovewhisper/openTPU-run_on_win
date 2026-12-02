(async()=>{
  const r=await fetch("http://127.0.0.1:8766/article_final.html");
  const t=await r.text();
  const i=t.indexOf("WXBODY-START"), j=t.indexOf("WXBODY-END");
  const html=t.slice(t.indexOf("-->",i)+3, t.lastIndexOf("<!--",j)).trim();
  const doc=new DOMParser().parseFromString(html,"text/html");
  const txt=doc.body.textContent||"";
  const b=[...document.querySelectorAll(".ProseMirror")].pop();
  b.focus();
  const dt=new DataTransfer();
  dt.setData("text/html", html);
  dt.setData("text/plain", txt);
  const ev=new ClipboardEvent("paste", {clipboardData:dt, bubbles:true, cancelable:true});
  const accepted=!b.dispatchEvent(ev);
  await new Promise(x=>setTimeout(x,4000));
  const hs=b.querySelectorAll("h1,h2,h3,h4").length;
  const ps=b.querySelectorAll("p").length;
  const imgs=[...b.querySelectorAll("img")].filter(x=>(x.getAttribute("src")||"").includes("qpic")).length;
  const strongs=b.querySelectorAll("strong,b").length;
  return JSON.stringify({accepted, hs, ps, imgs, strongs, txtLen:(b.innerText||"").length});
})()
