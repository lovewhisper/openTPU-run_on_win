(()=>{
  const b=[...document.querySelectorAll(".ProseMirror")].pop();
  const out=[];
  const walk=(n,depth)=>{
    for(const c of n.children){
      const t=(c.innerText||"").trim();
      if(t && (t.startsWith("一、")||t.startsWith("二、")||t.startsWith("三、")||t.startsWith("四、")||t.startsWith("五、")||t.startsWith("openTPU 拆解"))){
        const cs=getComputedStyle(c);
        out.push({tag:c.tagName, cls:String(c.className).slice(0,36), txt:t.slice(0,30).replace(/\n/g,"⏎"),
          fs:cs.fontSize, fw:cs.fontWeight, color:cs.color,
          mTop:cs.marginTop, mBottom:cs.marginBottom, lh:cs.lineHeight});
      } else if(c.children.length && depth<5){
        walk(c,depth+1);
      }
    }
  };
  walk(b,0);
  return JSON.stringify(out, null, 1);
})()
