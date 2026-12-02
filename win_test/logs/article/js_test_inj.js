(async()=>{
  const b=[...document.querySelectorAll(".ProseMirror")].pop();
  b.focus();
  const sel=window.getSelection();
  const r=document.createRange();
  const last=b.lastChild;
  r.setStartAfter(last); r.collapse(true);
  sel.removeAllRanges(); sel.addRange(r);
  document.execCommand("insertHTML", false, '<h2 style="margin:10px 0;font-size:20px;font-weight:600;">ZZ测试标题ZZ</h2><p style="margin:0 0 14px;">ZZ测试段落<b>加粗部分</b>结尾</p>');
  await new Promise(x=>setTimeout(x,400));
  // 检查是否成为独立块
  const h=[...b.querySelectorAll("h1,h2,h3,h4")].filter(e=>e.textContent.includes("ZZ测试标题ZZ"));
  const p=[...b.querySelectorAll("p")].filter(e=>e.textContent.includes("ZZ测试段落"));
  return JSON.stringify({hTags:h.length, pTags:p.length,
    hStyle:h.length?h[0].getAttribute("style"):"-", pStyle:p.length?p[0].getAttribute("style"):"-",
    totalH:[...b.querySelectorAll("h1,h2,h3,h4")].length, totalP:[...b.querySelectorAll("p")].length});
})()
