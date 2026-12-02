(async()=>{
  const TOKEN="2074418335";
  const r=await fetch("http://127.0.0.1:8766/t.png");
  const b=await r.blob();
  const fd=new FormData();
  fd.append("file",b,"t.png");
  fd.append("name","t.png");
  const res=await fetch("/cgi-bin/uploadimg?action=upload_material&f=json&token="+TOKEN+"&lang=zh_CN",
    {method:"POST",body:fd,credentials:"include"});
  const t=await res.text();
  return JSON.stringify({status:res.status, body:t.slice(0,500)});
})()
