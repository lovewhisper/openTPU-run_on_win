(()=>{
  const el=document.querySelector(".title_box, .edui-title, form");
  const sc=document.scrollingElement||document.documentElement;
  sc.scrollTop=0;
  const w=[...document.querySelectorAll("*")].filter(e=>e.scrollHeight>800);
  const t=document.querySelector("textarea.js_title");
  const r=t?t.getBoundingClientRect():null;
  return JSON.stringify({scrollTop:sc.scrollTop, titleRect:r?{x:Math.round(r.x),y:Math.round(r.y),w:Math.round(r.width),h:Math.round(r.height)}:null,
    vis:t?getComputedStyle(t).visibility+" "+getComputedStyle(t).display:null});
})()
