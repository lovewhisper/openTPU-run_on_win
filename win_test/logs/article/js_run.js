(async()=>{
  const K=0, NAME="fig2.png";
  const b=[...document.querySelectorAll(".ProseMirror")].pop();
  const holes=[...b.querySelectorAll("img")].filter(x=>x.className.includes("ProseMirror-separator"));
  const t=holes[K];
  if(!t) return JSON.stringify({ok:false, why:"no hole", K:K, holes:holes.length});
  b.focus();
  const r=document.createRange(); r.setStartBefore(t); r.collapse(true);
  const s=window.getSelection(); s.removeAllRanges(); s.addRange(r);
  const res=await fetch("http://127.0.0.1:8766/"+NAME);
  const bl=await res.blob();
  const f=new File([bl],NAME,{type:"image/png"});
  const dt=new DataTransfer(); dt.items.add(f);
  const inp=document.querySelector("input[type=file]");
  inp.files=dt.files;
  inp.dispatchEvent(new Event("input",{bubbles:true}));
  inp.dispatchEvent(new Event("change",{bubbles:true}));
  return JSON.stringify({ok:true, K:K, NAME:NAME, holes:holes.length});
})()