(()=>{
  const btns=[...document.querySelectorAll("button, a.weui-desktop-btn, .weui-desktop-btn")];
  const out=btns.filter(b=>(b.innerText||"").includes("保存为草稿")||(b.innerText||"").includes("存草稿"))
    .map(b=>({t:(b.innerText||"").trim().slice(0,14), cls:(b.className||"").toString().slice(0,60),
      vis:!!(b.offsetWidth||b.offsetHeight)}));
  return JSON.stringify(out);
})()
