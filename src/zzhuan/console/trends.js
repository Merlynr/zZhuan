// Hourly buckets represent absolute instants. Days follow the hub's calendar.
function windowFor(days,now=Date.now()){
  const zone=STATE.health.timezone;
  const date=new Intl.DateTimeFormat('sv-SE',{timeZone:zone});
  const hourly=days===1;
  const end=hourly?now:Date.parse(date.format(now));
  const step=hourly?3600000:86400000;
  const start=end-((hourly?24:days)-1)*step;
  const day=t=>hourly?date.format(t):new Date(t).toISOString().slice(0,10);
  const stamp=t=>hourly?time(t).slice(0,2):day(t);
  const series=[];
  for(let t=start;t<=end;t+=step){
    const key=stamp(t);
    series.push({instant:t,key:hourly?day(t)+'T'+key:key,label:hourly?key+':00':key.slice(5),count:0});
  }
  const query=new URLSearchParams({grain:hourly?'hour':'day',date_from:day(start),date_to:day(end)});
  return {query,series,hourly};
}
async function volume(days){
  const {query,series,hourly}=windowFor(days);
  const {buckets}=await api('/v1/analytics/event-volume?'+query);
  const sources=new Map();
  for(const b of buckets){
    const matches=series.filter(item=>b.bucket.startsWith(item.key));
    if(!matches.length)continue;
    // A repeated hour at the end of DST has two different UTC offsets.
    const item=hourly?matches.find(m=>{
      const offset=m.instant-Date.parse(b.bucket);
      return offset>=0&&offset<3600000;
    }):matches[0];
    if(item){item.count+=b.count;sources.set(b.source,(sources.get(b.source)||0)+b.count);}
  }
  return {series,sources,total:series.reduce((sum,b)=>sum+b.count,0)};
}
let chart=null;
function renderChart(){
  const box=$('volumeBox'),w=box.clientWidth,h=box.clientHeight;
  if(!w||!chart)return;
  const {series,total}=chart;
  $('chartMeta').innerHTML='可见事件 <b>'+number(total)+'</b> 条　'+esc(STATE.health.timezone);
  if(!total){box.innerHTML='<div class="empty">此时段暂无可见事件</div>';return;}
  const max=Math.max(...series.map(b=>b.count)),step=Math.max(1,Math.pow(10,Math.floor(Math.log10(max/4))));
  const ceiling=Math.max(4,Math.ceil(max/4/step)*step*4);
  const left=14+String(ceiling).length*7,right=w-14,base=h-23;
  const coord=series.map(({count},i)=>[left+i*(right-left)/(series.length-1),base-count*(base-9)/ceiling]);
  let line='M'+coord[0],grid='',ticks='';
  for(let i=1;i<coord.length;i++){
    const [x,y]=coord[i],[px,py]=coord[i-1],mid=(px+x)/2;
    line+=` C${mid} ${py} ${mid} ${y} ${x} ${y}`;
  }
  for(let i=0;i<=4;i++){
    const y=base-i*(base-9)/4;
    grid+=`<path stroke="var(--border)" stroke-dasharray="4 4" d="M${left} ${y}H${right}"/><text x="0" y="${y+4}">${+(ceiling*i/4).toFixed(2)}</text>`;
  }
  const n=Math.min(series.length-1,Math.max(2,Math.floor((right-left)/62))),last=coord.at(-1);
  for(let i=0;i<=n;i++){
    const j=Math.round(i*(series.length-1)/n);
    ticks+=`<text text-anchor="middle" x="${coord[j][0]}" y="${h-2}">${series[j].label}</text>`;
  }
  box.innerHTML=`<svg aria-label="事件趋势" fill="currentColor" font-size="11">
    <defs><linearGradient id="area" x2="0" y2="1"><stop stop-color="#2f99ff" stop-opacity=".46"/><stop offset="1" stop-color="#167cff" stop-opacity=".03"/></linearGradient></defs>
    ${grid}${ticks}<path d="${line} L${right} ${base} H${left}Z" fill="url(#area)"/>
    <path d="${line}" fill="none" stroke="#429fff" stroke-width="2.5"/>
    <circle id="marker" cx="${last[0]}" cy="${last[1]}" r="4" fill="#419eff" stroke="#c7eeff" stroke-width="1.5"/>
    </svg><div id="tip" hidden></div>`;
  box.onpointermove=e=>{
    const x=e.clientX-box.getBoundingClientRect().left;
    const j=Math.min(series.length-1,Math.max(0,Math.round((x-left)/(right-left)*(series.length-1))));
    $('tip').textContent=series[j].label+'　'+number(series[j].count)+' 条';
    $('tip').hidden=false;
    $('tip').style.left=Math.max(0,Math.min(w-$('tip').offsetWidth,x-50))+'px';
    $('marker').setAttribute('cx',coord[j][0]);$('marker').setAttribute('cy',coord[j][1]);
  };
  box.onpointerleave=()=>{
    $('tip').hidden=true;
    $('marker').setAttribute('cx',last[0]);
    $('marker').setAttribute('cy',last[1]);
  };
}
new ResizeObserver(renderChart).observe($('volumeBox'));
function showChart(data){
  chart=data;
  $('volumeBox').onpointermove=$('volumeBox').onpointerleave=null;
  if(chart)renderChart();
  else{
    $('chartMeta').textContent='';
    $('volumeBox').innerHTML='<div class="empty">统计不可用，请检查连接和事件读取权限</div>';
  }
}
async function loadVolume(){
  const id=++chartRequest;
  const data=await volume(period).catch(()=>null);
  if(id===chartRequest)showChart(data);
}
$('period').querySelectorAll('button').forEach(b=>b.onclick=()=>{
  period=Number(b.dataset.days);
  for(const btn of $('period').children)btn.classList.toggle('active',btn===b);
  loadVolume();
});
async function loadFeed(){
  try{
    const {items}=await api('/v1/events?limit=4');
    $('feed').replaceChildren();
    for(const event of items){
      const [name,img,color]=styleOf(event.source);
      const b=document.createElement('button');
      b.className='feed-row';
      b.innerHTML=tile(img,color)+'<span>'+esc(event.summary||event.event_type)+'<small>'+esc(name)+'</small></span><time>'+esc(time(event.occurred_at))+'</time>';
      b.onclick=()=>showDetail(event.event_type,event);
      $('feed').append(b);
    }
    if(!items.length)$('feed').innerHTML='<div class="empty">暂无可见事件</div>';
  }catch(e){$('feed').innerHTML='<div class="empty">无法读取事件，请检查连接和权限</div>';}
}
async function loadDashboard(){
  const id=++chartRequest;
  const daily=volume(1).catch(()=>null);
  const trend=period===1?daily:volume(period).catch(()=>null);
  const [day,data]=await Promise.all([daily,trend,loadFeed()]);
  $('kpiDay').textContent=day?'近 24 小时　'+number(day.total)+' 条':'近 24 小时　—';
  STATE.daySources=day?.sources;
  renderSources();
  if(id===chartRequest)showChart(data);
}
