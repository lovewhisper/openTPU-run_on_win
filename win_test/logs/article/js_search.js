(()=>{
  const b=[...document.querySelectorAll(".ProseMirror")].pop();
  const t=(b.innerText||"");
  const keys=["先看这块卡","矩阵单元","MXU","五道检查","搭 server","适合谁","一、","二、","三、","四、","五、"];
  const out={};
  keys.forEach(k=>{out[k]=t.includes(k)});
  const el=[...b.querySelectorAll("*")].filter(e=>e.childElementCount<3&&(e.textContent||"").trim().startsWith("一、")).slice(0,3)
    .map(e=>({tag:e.tagName,cls:String(e.className).slice(0,30)}));
  return JSON.stringify({found:out, firstHeadEls:el, totalLen:t.length}, null, 1);
})()
