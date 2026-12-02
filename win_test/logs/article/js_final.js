(()=>{
  const b=[...document.querySelectorAll(".ProseMirror")].pop();
  const im=[...b.querySelectorAll("img")].filter(x=>(x.getAttribute("src")||"").includes("qpic"));
  const h1=b.querySelectorAll("h1").length, h2=b.querySelectorAll("h2").length, h3=b.querySelectorAll("h3").length;
  const strongs=b.querySelectorAll("strong").length;
  const blocks=b.querySelectorAll("blockquote,div[class*=code],pre").length;
  const sec=b.innerText.includes("一、先看")&&b.innerText.includes("五、这套");
  return JSON.stringify({imgs:im.length, h1, h2, h3, strongs, allSections:sec,
    firstImg:im[0]?(im[0].getAttribute("src")||"").slice(-20):"-",
    order:im.map(x=>(x.getAttribute("src")||"").slice(14,24))});
})()
