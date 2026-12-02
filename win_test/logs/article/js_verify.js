(()=>{
  const b=[...document.querySelectorAll(".ProseMirror")].pop();
  const hs=[...b.querySelectorAll("h1,h2,h3,h4")];
  const ps=[...b.querySelectorAll("p")];
  return JSON.stringify({totalH:hs.length, totalP:ps.length,
    testH:hs.filter(e=>e.textContent.includes("ZZ")).map(e=>e.textContent.slice(0,12)),
    testP:ps.filter(e=>e.textContent.includes("ZZ")).map(e=>e.textContent.slice(0,14)),
    lastText:(b.innerText||"").slice(-60).replace(/\n/g,"|")});
})()
