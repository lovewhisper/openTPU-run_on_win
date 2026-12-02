(()=>{
  const t=document.querySelector('[data-placeholder="请在这里输入标题"]');
  if(!t) return "no el";
  t.focus();
  document.execCommand("insertText", false, "一片 Kintex-7 上跑 Qwen3：openTPU 的硬件架构、上板实测，和给本地智能体用的 server");
  return JSON.stringify({txt:(t.innerText||"").slice(0,80), len:(t.innerText||"").length});
})()
