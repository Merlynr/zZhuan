const icons={
 grid:'M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z',
 db:'M4 6c0-4 16-4 16 0s-16 4-16 0v12c0 4 16 4 16 0V6 M4 12c0 4 16 4 16 0',
 pulse:'M2 12h5l3-9 4 18 3-9h5',
 send:'M3 10L21 3l-7 18-3-8-8-3z M11 13L21 3',
 sliders:'M3 6h4m4 0h10M3 12h11m4 0h3M3 18h6m4 0h8 M7 4h4v4H7z M14 10h4v4h-4z M9 16h4v4H9z',
 cpu:'M5 5h14v14H5z M9 9h6v6H9z M9 2v3m6-3v3M9 19v3m6-3v3M2 9h3m-3 6h3m14-6h3m-3 6h3',
 tool:'M21 6a6 6 0 0 1-7 8l-7 7a3 3 0 0 1-4-4l7-7a6 6 0 0 1 8-7l-4 4 3 3z',
 lock:'M5 10h14v11H5z M8 10V7a4 4 0 0 1 8 0v3m-4 5v2',
 menu:'M3 5h18M3 12h18M3 19h18',
 layers:'M2 7l10-5 10 5-10 5z M2 12l10 5 10-5M2 17l10 5 10-5',
 search:'M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0z M15 15l6 6',
 sun:'M16 12a4 4 0 1 1-8 0 4 4 0 1 1 8 0zM12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M5 19l1.5-1.5m11-11L19 5',
 bell:'M4 18h16l-2-4V9a6 6 0 0 0-12 0v5z M10 21q2 2 4 0M12 2v1',
 refresh:'M20 9A8.5 8.5 0 1 0 20 15M20 4v5h-5',
 plus:'M12 4v16M4 12h16', x:'M5 5l14 14M19 5L5 19',
 network:'M9 3h6v5H9z M3 16h6v5H3z M15 16h6v5h-6z M12 8v4m-6 4v-4h12v4',
 expand:'M4 9V4h5m6 0h5v5M4 15v5h5m6 0h5v-5',
 clock:'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0z M12 7v5l4 2',
 arrow:'M4 12h16m-6-6 6 6-6 6',
 stock:'M3 4v16h18M6 15l5-6 4 3 6-8M16 4h5v5',
 life:'M5 12a7 7 0 1 0 14 0 7 7 0 1 0-14 0M9 12l2 2 4-4M12 2v3m0 14v3M2 12h3m14 0h3',
 brain:'M12 5a3 3 0 0 0-6 1 4 4 0 0 0-2 6 4 4 0 0 0 2 6 3 3 0 0 0 6 1V5a3 3 0 0 1 6 1 4 4 0 0 1 2 6 4 4 0 0 1-2 6 3 3 0 0 1-6 1M6 6l2 2m10-2-2 2M4 12h3m13 0h-3M8 16l-2 2m10-2 2 2',
 hook:'M10 4a4 4 0 1 1 6 5M10 4 5 15m2-4a4 4 0 1 0 3 6h9m-4-2a4 4 0 1 1 1 5M12 6l6 10',
 spark:'M12 4Q12 12 21 13Q12 14 12 22Q11 14 3 13Q11 12 12 4ZM19 2v6m-3-3h6'
};
function icon(key){
  if(key==='brand')return '<svg viewBox="0 0 40 40"><path fill="#45ceff" d="M2 13 10 4H38L21 21H10l9-8z"/><path fill="#3388ff" d="M38 27 30 36H2l17-17h11l-8 8z"/><path fill="#9aecff" d="m10 21 9-8h11l-9 8z"/></svg>';
  return `<svg width="18" height="18" viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linejoin="round" stroke-linecap="round"><path d="${icons[key]}"/></svg>`;
}
function tile(name,tone){return `<i class="tile" style="--tone:${tone}">${icon(name)}</i>`;}
document.querySelectorAll('[data-icon]').forEach(el=>el.innerHTML=icon(el.dataset.icon));

// Layered translucent faces share the same light direction across all four illustrations.
document.querySelectorAll('[data-art]').forEach((el,i)=>{
  const color=['#439aff','#23d9bc','#9c7bff','#ffb553'][i];
  el.parentElement.style.setProperty('--tint',color);
  const face=(d,alpha=1)=>`<path d="${d}" opacity="${alpha}" fill="url(#glass${i})" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"/>`;
  const stack=[30,16,2].map((y,j)=>`<g transform="translate(0 ${y})">${face('M14 23 45 8 76 23v6L45 45 14 29Z',.75)}${face('M14 23 45 8 76 23 45 39Z')}<path d="m15 23 30 16 30-16" fill="none" stroke="#fff" opacity=".72"/></g>`).join('');
  const db=[30,15,0].map(y=>`<g transform="translate(0 ${y})">${face('M21 20a24 9 0 0 1 48 0v15a24 9 0 0 1-48 0Z')}<ellipse cx="45" cy="20" rx="24" ry="9" fill="currentColor" fill-opacity=".48" stroke="#baffee"/><circle cx="31" cy="33" r="1.7" fill="#dffffa"/></g>`).join('');
  const plane=face('M9 39 79 10 59 74 37 56 25 66 26 46Z')+face('M9 39 79 10 26 46Z')+face('M25 66 26 46 79 10 34 53Z')+face('M34 53 79 10 59 74Z')+'<path d="M9 39 79 10 34 53 59 74" fill="none" stroke="#eeeaff"/>';
  const shield=face('M12 20 42 7 70 19V38Q70 60 42 76Q12 60 12 38Z',.6)+face('M20 22 49 10 76 22V38Q76 60 49 77Q20 60 20 38Z')+face('M49 10 76 22V38Q76 60 49 77Z',.75)+'<path d="m36 40 9 9 15-18" fill="none" stroke="#fff3d3" stroke-width="4" stroke-linecap="round" stroke-linejoin="round"/>';
  el.innerHTML=`<svg viewBox="0 0 90 86"><defs><linearGradient id="glass${i}" x2=".8" y2="1"><stop stop-color="#fff" stop-opacity=".55"/><stop offset=".42" stop-color="currentColor" stop-opacity=".7"/><stop offset="1" stop-color="currentColor" stop-opacity=".16"/></linearGradient></defs>${[stack,db,plane,shield][i]}</svg>`;
});
