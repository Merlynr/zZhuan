// Draw the dense particle field once per resize. Only SVG flow markers animate.
function paintGlobe(canvas) {
  const w = canvas.clientWidth, h = canvas.clientHeight;
  if (!w || !h) return;
  const ratio = Math.min(2, devicePixelRatio || 1);
  canvas.width = w * ratio;
  canvas.height = h * ratio;
  const c = canvas.getContext('2d');
  c.scale(ratio,ratio);
  c.translate(w/2,h/2);
  const scale = Math.min(w/395,h/320);
  c.scale(scale,scale);
  const tau = Math.PI*2;
  function halo(x,y,r,...colors) {
    const g = c.createRadialGradient(x,y,0,x,y,r);
    colors.forEach((color,i)=>g.addColorStop(i/(colors.length-1),color));
    c.fillStyle=g;
    c.fillRect(x-r,y-r,r*2,r*2);
  }
  function point(x,y,r) {
    c.beginPath(); c.arc(x,y,r,0,tau); c.fill();
  }
  let seed=31;
  const rnd=()=> (seed=seed*16807%2147483647)/2147483647;
  halo(0,0,174,'#0958ff77','#0a6cff6b','#135dff00');
  c.fillStyle='#7ecbff';
  for(let i=0;i<510;i++){
    c.globalAlpha=rnd()**2;
    point((rnd()-.5)*w/scale,(rnd()-.5)*h/scale,rnd()*.95);
  }
  c.globalAlpha=1;
  halo(0,0,120,'#06265b','#092658','#09469eff','#1265ff00');
  const skin=c.createRadialGradient(0,0,0,0,0,101);
  for(const [t,col] of [[0,'#061c42'],[.4,'#092859'],[.8,'#083574'],[.94,'#0953ae'],[.99,'#238af5'],[1,'#94eaff']])skin.addColorStop(t,col);
  c.fillStyle=skin;point(0,0,101);
  c.globalCompositeOperation='lighter';
  // Orthographic projection of rippled latitude lines on a tilted sphere.
  for(let j=0;j<=86;j++){
    const lat=(j/86-.5)*Math.PI, n=Math.floor(168*Math.cos(lat));
    for(let i=0;i<n;i++){
      const a=i/n*tau;
      const b=lat+(.115*Math.cos(a*3+lat*5)+.056*Math.sin(a*5-lat*3))*Math.cos(lat);
      const x=100*Math.cos(a)*Math.cos(b), z=Math.sin(a)*Math.cos(b);
      if(z<0)continue;
      const y=100*Math.sin(b), edge=(1-z)**1.35;
      const light=(.21+.7*edge+.24*Math.sin(b*10+a*3)**4)*Math.min(1,(1-z)*3.7);
      c.globalAlpha=light*(.54+rnd()*.45);
      c.fillStyle=rnd()>.27?'#36a3ff':'#81f6ff';
      point(x*.94+y*.341,y*.94-x*.341,.45+rnd()*.6);
    }
  }
  c.globalAlpha=1;
  for(let i=0;i<3;i++){
    c.beginPath();c.arc(0,0,103+i*5,0,tau);
    c.strokeStyle=['#49bcff8c','#3390ff66','#4486ef44'][i];c.lineWidth=.7;c.stroke();
  }
  function orbit(rx,ry,angle,t,color) {
    c.save();c.rotate(angle);
    c.strokeStyle=color;c.lineWidth=.85;
    c.beginPath();c.ellipse(0,0,rx,ry,0,0,tau);c.stroke();
    const x=rx*Math.cos(t),y=ry*Math.sin(t);
    halo(x,y,15,'#ddfeff','#048affaa','#357aff00');
    c.fillStyle='#ccffff';point(x,y,2.4);
    c.restore();
  }
  orbit(160,43,-.34,2.57,'#47aeffb0');
  orbit(153,53,.34,.7,'#307eff84');
  orbit(123,78,-.78,5.93,'#43a2ff90');
  orbit(137,92,.62,3.53,'#378cff59');
  for(const [x,y] of [[-99,-19],[92,-40],[-45,-90],[37,94]]){
    halo(x,y,18,'#6cffff','#208cff85','#198bff00');
  }
}

function drawRoutes() {
  const map=$('map'),w=map.clientWidth,h=map.clientHeight;
  if (!w || !h) return;
  paintGlobe($('globe'));
  const box=map.getBoundingClientRect(), vertical=matchMedia('(max-width:600px)').matches;
  const still=matchMedia('(prefers-reduced-motion: reduce)').matches;
  const routes=[...map.querySelectorAll('.node')].map((node,i)=>{
    const rect=node.getBoundingClientRect(), input=node.parentElement.id==="inNodes";
    const x=rect.left-box.left+(vertical?rect.width/2:input?rect.width:0);
    const y=rect.top-box.top+(vertical?(input?rect.height:0):rect.height/2);
    const cx=w/2, cy=h/2;
    const dx=vertical?0:(cx-x)*.55,dy=vertical?(cy-y)*.55:0;
    const path=input ? `M${x} ${y} C${x+dx} ${y+dy} ${cx-dx} ${cy-dy} ${cx} ${cy}`
      : `M${cx} ${cy} C${cx-dx} ${cy-dy} ${x+dx} ${y+dy} ${x} ${y}`;
    const off=node.classList.contains('off'), active=node.classList.contains('active-flow');
    const color=off?'#607593':active?'#38ccba':'#489dfa';
    const curve=document.createElementNS('http://www.w3.org/2000/svg','path');
    curve.setAttribute('d',path);
    const length=curve.getTotalLength();
    function arrow(reverse){
      // Place arrows near the node so the central sphere never hides them.
      const fraction=vertical ? .12 : .19;
      const d=length*(input?fraction:1-fraction);
      const p=curve.getPointAtLength(d);
      const q=curve.getPointAtLength(d+1);
      const angle=Math.atan2(q.y-p.y,q.x-p.x)*180/Math.PI;
      const both=node.dataset.direction==='both';
      return `<path transform="translate(${p.x},${p.y}) rotate(${angle}) translate(${both?(reverse?-6:6):0},0) rotate(${reverse?180:0})"
        d="M-4 -4L1 0 -4 4" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>`;
    }
    return `<g fill="none" stroke="${color}">
      <path d="${path}" opacity=".11" stroke-width="6"/>
      <path d="${path}" opacity=".8" stroke-dasharray="${off?'4 6':'none'}" stroke-width="1.4"/>
      <circle cx="${x}" cy="${y}" r="3" fill="${color}"/>
      ${off?'':arrow(false)+(node.dataset.direction==='both'?arrow(true):'')}
      ${!active||still?'':`<g><circle r="11" fill="url(#glow)" stroke="none"/><circle r="2.6" fill="white"/>
        <animateMotion dur="${2.7+i*.16}s" begin="-${i*.89+1}s" path="${path}" repeatCount="indefinite"/></g>`}
    </g>`;
  });
  $('routes').innerHTML='<defs><radialGradient id="glow"><stop stop-color="#63eaff"/><stop offset="1" stop-color="#1581ff" stop-opacity="0"/></radialGradient></defs>'+routes.join('');
}
const mapObserver=new ResizeObserver(drawRoutes);
mapObserver.observe($('map'));
new ResizeObserver(()=>paintGlobe($('gateGlobe'))).observe($('gateGlobe'));
matchMedia('(prefers-reduced-motion: reduce)').addEventListener('change',drawRoutes);
