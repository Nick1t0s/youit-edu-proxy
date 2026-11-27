const h=(t,a)=>{if(t.length!==a.length)return!1;const n=new Set(t.map(e=>e.id));return a.every(e=>n.has(e.id))};export{h};
