(()=>{
  const th=[...document.querySelectorAll(".weui-desktop-img-picker__img-thumb")];
  const urls=th.map(e=>{
    let b=(getComputedStyle(e).backgroundImage||"").replace(/^url\(["']?|["']?\)$/g,"");
    b=b.replace(/&amp;/g,"&");
    return b.replace("/640?","/0?");
  });
  return JSON.stringify(urls);
})()
