(()=>{
  const btn=[...document.querySelectorAll("button")].find(b=>(b.innerText||"").trim()==="保存为草稿"&&b.clientWidth>0);
  if(!btn) return "no btn";
  btn.click();
  return "clicked";
})()
