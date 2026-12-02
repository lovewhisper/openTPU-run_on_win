(async()=>{
  const r=await fetch("http://127.0.0.1:8766/article_final.html");
  const t=await r.text();
  const i=t.indexOf("WXBODY-START"), j=t.indexOf("WXBODY-END");
  const html=t.slice(t.indexOf("-->",i)+3, t.lastIndexOf("<!--",j)).trim();
  const b=[...document.querySelectorAll(".ProseMirror")].pop();
  b.focus();
  const ok=document.execCommand("insertHTML", false, html);
  return JSON.stringify({ret:ok, hlen:html.length, textLen:(b.innerText||"").length, imgs:b.querySelectorAll("img").length});
})()
