(async()=>{
  const NAME="fig1.png";
  const r=await fetch("http://127.0.0.1:8766/"+NAME);
  const b=await r.blob();
  const f=new File([b], NAME, {type:"image/png"});
  const dt=new DataTransfer();
  dt.items.add(f);
  const inp=document.querySelector("input[type=file]");
  inp.files=dt.files;
  inp.dispatchEvent(new Event("input",{bubbles:true}));
  inp.dispatchEvent(new Event("change",{bubbles:true}));
  return JSON.stringify({ok:true, size:f.size, n:inp.files.length});
})()
