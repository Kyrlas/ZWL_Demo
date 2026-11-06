'use strict';

(() => {
  const form = document.querySelector('#window');
  const fields = form.elements;
  const submit = form.querySelector('button[type=submit]');
  const chart = document.querySelector('#chart');
  const status = document.querySelector('#status');
  const detail = document.querySelector('#detail');
  const buttons = [...document.querySelectorAll('[data-direction]')];
  let filter = 0;
  let rendered = [];
  let hovered = null;
  let pinned = null;

  async function request(path, params) {
    const response = await fetch(path + (params ? '?' + new URLSearchParams(params) : ''));
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || 'Request failed');
    return data;
  }

  function option(value, text) {
    return new Option(text, value);
  }

  async function loadPoints() {
    submit.disabled = true;
    const line = fields.line.value;
    fields.first.replaceChildren();
    fields.last.replaceChildren();
    const points = await request('/api/points', {line});
    if (fields.line.value !== line) return;
    const counts = new Map();
    for (const p of points) counts.set(p.bpuic, (counts.get(p.bpuic) || 0) + 1);
    const choices = points.filter(p => counts.get(p.bpuic) === 1).sort((a,b) => a.line_km - b.line_km);
    for (const field of [fields.first, fields.last]) {
      field.replaceChildren(...choices.map(p => option(p.bpuic, p.name + ' · ' + p.bpuic)));
    }
    if (choices.length < 2) {
      status.textContent = 'This line has fewer than two unambiguous operating points.';
      return;
    }
    fields.last.selectedIndex = choices.length - 1;
    if (line === '500' && choices.some(p => p.bpuic === '8500010')
        && choices.some(p => p.bpuic === '8500218')) {
      fields.first.value = '8500010';
      fields.last.value = '8500218';
    }
    submit.disabled = false;
    status.textContent = 'Choose a window and draw.';
  }

  function svg(tag, attrs, parent = chart, label) {
    const node = document.createElementNS('http://www.w3.org/2000/svg', tag);
    for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
    if (label !== undefined) node.textContent = label;
    parent.append(node);
    return node;
  }

  const time = s => [Math.floor(s / 3600), Math.floor(s / 60) % 60]
    .map(v => String(v).padStart(2, '0')).join(':');

  function refresh() {
    const current = hovered || pinned;
    for (const item of rendered) {
      item.node.toggleAttribute('hidden', filter !== 0 && item.direction !== filter);
      item.node.classList.toggle('active', item === current);
      item.node.classList.toggle('dim', !!current && item !== current);
      item.node.setAttribute('aria-pressed', String(item === pinned));
    }
    const visible = rendered.filter(item => filter === 0 || item.direction === filter).length;
    status.textContent = visible + ' train paths shown';
    detail.textContent = current ? current.description : 'Hover or click a train to inspect it.';
  }

  function draw(data) {
    chart.replaceChildren();
    rendered = [];
    hovered = pinned = null;
    const left = 75, right = 1220, upper = 155, lower = 650;
    const x = m => left + (right - left) * m / data.distance_m;
    const y = s => upper + (lower - upper) * (s - data.start_s) / (data.end_s - data.start_s);
    const names = new Map(data.points.map(p => [p.bpuic, p.name]));
    const defs = svg('defs', {});
    const clip = svg('clipPath', {id:'window-clip'}, defs);
    svg('rect', {x:left-1,y:upper,width:right-left+2,height:lower-upper}, clip);
    svg('rect', {x:left,y:upper,width:right-left,height:lower-upper,fill:'#152332'});
    const duration = data.end_s - data.start_s;
    const tick = [60,120,300,600,900,1800,3600,7200,14400].find(v => duration / v <= 10);
    const ticks = [data.start_s];
    for (let s = Math.ceil((data.start_s + tick / 2) / tick) * tick;
         s < data.end_s - tick / 2; s += tick) ticks.push(s);
    ticks.push(data.end_s);
    for (const s of ticks) {
      svg('line',{x1:left,x2:right,y1:y(s),y2:y(s),stroke:'#3a5169'});
      if (duration >= 60 || s === data.start_s)
        svg('text',{x:left-10,y:y(s)+4,'text-anchor':'end'},chart,time(s));
    }
    let previousLabel = -Infinity;
    data.points.forEach((p, i) => {
      const px = x(p.distance_m);
      const named = p.name !== p.bpuic;
      svg('line',{x1:px,x2:px,y1:upper-9,y2:lower,stroke:named?'#344c64':'#293c52',
        'stroke-dasharray':named?'none':'3 5'});
      const dot = svg('circle',{cx:px,cy:upper-10,r:3,fill:'#9bb9d6'});
      svg('title',{},dot,p.name + ' · ' + p.bpuic);
      const endpoint = i === 0 || i === data.points.length - 1;
      if (endpoint || (named && px - previousLabel >= 26 && right - px >= 26)) {
        const label = p.name.length > 23 ? p.name.slice(0,22) + '…' : p.name;
        const node = svg('text',{class:'station',x:px,y:upper-17,
          transform:'rotate(-55 '+px+' '+(upper-17)+')'},chart,label);
        svg('title',{},node,p.name);
        previousLabel = px;
      }
    });
    svg('text',{x:left,y:lower+24},chart,'0 km');
    svg('text',{x:right,y:lower+24,'text-anchor':'end'},chart,(data.distance_m/1000).toFixed(2)+' km');
    const paths = svg('g',{'clip-path':'url(#window-clip)'});
    for (const train of data.trains) {
      const label = [train.service, train.train_number].filter(Boolean).join(' ') || train.trip_id;
      const node = svg('g',{class:'train '+(train.direction > 0 ? 'east' : 'west'),
        tabindex:0,role:'button','aria-label':label},paths);
      const coords = train.events.flatMap(e => [[x(e.distance_m),y(e.arrival_s)],[x(e.distance_m),y(e.departure_s)]]);
      const points = coords.map(pair => pair.join(',')).join(' ');
      svg('polyline',{points,fill:'none',stroke:'transparent','stroke-width':12,'pointer-events':'stroke'},node);
      svg('polyline',{class:'trace',points,fill:'none',stroke:'currentColor','stroke-width':1.5,'pointer-events':'none'},node);
      let best;
      for (let i=1;i<coords.length;i++) {
        const [ax,ay] = coords[i-1], [bx,by] = coords[i];
        const dx=bx-ax, dy=by-ay;
        if (!dx) continue;
        const low = Math.max(0,Math.min((left-ax)/dx,(right-ax)/dx),dy?(upper-ay)/dy:0);
        const high = Math.min(1,Math.max((left-ax)/dx,(right-ax)/dx),dy?(lower-ay)/dy:1);
        const span = (high-low)*Math.abs(dx);
        if (span > 25 && (!best || span > best.span)) {
          const t=(low+high)/2;
          best={span,px:ax+t*dx,py:ay+t*dy,angle:Math.atan2(dy*Math.sign(dx),Math.abs(dx))*180/Math.PI};
        }
      }
      if (best) svg('text',{x:best.px,y:best.py-4,'text-anchor':'middle',
        transform:'rotate('+best.angle+' '+best.px+' '+best.py+')'},node,train.train_number || label);
      for (const e of train.events) svg('circle',{class:'stop',cx:x(e.distance_m),cy:y(e.arrival_s),
        r:2.7,fill:'currentColor','pointer-events':'none'},node);
      const description = [label,train.headsign,...train.events.filter(e=>names.has(e.bpuic)).map(e=>
        names.get(e.bpuic)+' '+time(e.arrival_s)+(e.departure_s !== e.arrival_s?'–'+time(e.departure_s):''))]
        .filter(Boolean).join(' · ');
      const item = {node,direction:train.direction,description};
      rendered.push(item);
      function pin(){pinned=pinned===item?null:item;refresh();}
      node.addEventListener('pointerenter',()=>{hovered=item;refresh();});
      node.addEventListener('pointerleave',()=>{hovered=null;refresh();});
      node.addEventListener('focus',()=>{hovered=item;refresh();});
      node.addEventListener('blur',()=>{hovered=null;refresh();});
      node.addEventListener('click',pin);
      node.addEventListener('keydown',event=>{
        if(event.key==='Enter'||event.key===' '){event.preventDefault();pin();}
      });
    }
    refresh();
  }

  for (const button of buttons) button.addEventListener('click',()=>{
    filter=Number(button.dataset.direction);
    hovered=pinned=null;
    for(const control of buttons) control.setAttribute('aria-pressed',String(control===button));
    refresh();
  });
  fields.line.addEventListener('change',()=>loadPoints().catch(error=>{status.textContent=error.message;}));
  form.addEventListener('submit',async event=>{
    event.preventDefault();
    if(submit.disabled)return;
    const params=Object.fromEntries(new FormData(form));
    const name=field=>field.selectedOptions[0].textContent.split(' · ')[0];
    const title=name(fields.first)+' – '+name(fields.last);
    const controls=[...form.elements];
    for(const control of controls)control.disabled=true;
    status.textContent='Querying timetable…';
    try{
      draw(await request('/api/window',params));
      document.querySelector('#title').textContent=title;
    }catch(error){status.textContent=error.message;}
    finally{for(const control of controls)control.disabled=false;}
  });
  (async()=>{
    const lines=await request('/api/lines');
    fields.line.replaceChildren(...lines.map(line=>option(line.line_no,line.line_no+' · '+(line.name||''))));
    if(lines.some(line=>line.line_no==='500'))fields.line.value='500';
    await loadPoints();
    if(!submit.disabled)form.requestSubmit();
  })().catch(error=>{status.textContent=error.message;});
})();
