(()=>{
  const b=[...document.querySelectorAll(".ProseMirror")].pop();
  const h=b.innerHTML;
  return JSON.stringify({len:h.length, head:h.slice(0,600)});
})()
