(()=>{
  const th=[...document.querySelectorAll(".weui-desktop-img-picker__img-thumb")];
  const rows=th.map((e,i)=>{
    const p=e.closest("li,.weui-desktop-img-picker__item,[data-id]")||e.parentElement;
    const bg=(getComputedStyle(e).backgroundImage||"").replace(/^url\(["']?|["']?\)$/g,"");
    return {i, par:p?p.className.slice(0,50):"", attrs:p?[...p.attributes].map(a=>a.name+"="+a.value.slice(0,30)).join(" ").slice(0,140):"", bg:bg.slice(-70)};
  });
  return JSON.stringify({n:th.length, rows}, null, 1);
})()
