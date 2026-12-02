(() => {
  const items = [...document.querySelectorAll('*')].filter(e => {
    const s = getComputedStyle(e).backgroundImage || '';
    return s.includes('qpic');
  });
  const urls = items.map(e => {
    const m = getComputedStyle(e).backgroundImage.match(/https:[^"')]+/);
    return m ? m[0] : '';
  }).filter(Boolean).slice(0, 12);
  const head = document.querySelector('h2') ? document.querySelector('h2').textContent.trim() : '';
  return JSON.stringify({ head: head.slice(0, 24), n: items.length, urls });
})()
