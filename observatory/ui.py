# Copyright (c) 2026 Mike Brown
# SPDX-License-Identifier: GPL-3.0-or-later
"""
What every page shares: the head and style, the header with its navigation,
and the script helpers (charts, and the world map over data/outlines.json).
Styled as the VDL2 Observatory, so the observatories read as one family.
No external assets: it runs on a receiver with no internet.
"""

PAGES = [("/", "Overview"), ("/propagation", "Propagation"), ("/network", "Network"),
         ("/flights", "Flights"), ("/messages", "Messages")]

CSS = r"""
  :root{
    --bg:#0e1116; --panel:#161b22; --panel2:#1c232c; --line:#2b333d;
    --fg:#e6edf3; --dim:#8b98a5; --accent:#4aa8ff; --good:#3fb950;
    --warn:#d29922; --hot:#f778ba; --grid:#242c36;
    --coast:#46566a; --border:#5a6878; --state:#36414e; --land:#1d242d; --water:#141920;
    --place:#8593a1;
  }
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--fg);
    font:14px/1.4 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
  header{display:flex;align-items:baseline;gap:14px;flex-wrap:wrap;
    padding:16px 22px;border-bottom:1px solid var(--line);background:var(--panel)}
  header h1{font-size:18px;margin:0;font-weight:650;letter-spacing:.2px}
  header .sub{color:var(--dim);font-size:12.5px}
  header .spacer{flex:1}
  .nav{display:flex;gap:4px;flex-wrap:wrap}
  .nav a{color:var(--dim);text-decoration:none;font-size:13px;padding:4px 11px;
    border-radius:6px;border:1px solid transparent}
  .nav a:hover{color:var(--fg)}
  .nav a.on{color:var(--fg);background:var(--panel2);border-color:var(--line)}
  header .status{color:var(--dim);font-size:12px}
  .dot{display:inline-block;width:8px;height:8px;border-radius:50%;
    background:var(--good);margin-right:5px;vertical-align:middle}
  .controls{display:flex;gap:6px;flex-wrap:wrap;align-items:center}
  .controls button,.controls select,.controls input{background:var(--panel2);color:var(--dim);border:1px solid
    var(--line);padding:4px 10px;border-radius:6px;cursor:pointer;font-size:12px}
  .controls input{cursor:text;color:var(--fg)}
  .controls button.on{color:var(--fg);border-color:var(--accent);background:#182634}
  main{padding:18px 22px;max-width:1400px;margin:0 auto}
  .cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-bottom:18px}
  .card{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:14px 16px}
  .card .k{color:var(--dim);font-size:11.5px;text-transform:uppercase;letter-spacing:.6px}
  .card .v{font-size:26px;font-weight:600;margin-top:4px}
  .card .v small{font-size:13px;color:var(--dim);font-weight:400}
  .grid{display:grid;grid-template-columns:minmax(0,2fr) minmax(0,1fr);gap:14px}
  @media(max-width:900px){.grid{grid-template-columns:minmax(0,1fr)}}
  .panel{background:var(--panel);border:1px solid var(--line);border-radius:10px;
    padding:14px 16px 6px;margin-bottom:14px;overflow-x:auto}
  .panel h2{font-size:13px;margin:0 0 10px;font-weight:600;color:var(--fg);
    display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap}
  .panel h2 .hint{color:var(--dim);font-weight:400;font-size:11.5px}
  .note{color:var(--dim);font-size:12px;margin:4px 0 10px}
  .legend{display:flex;flex-wrap:wrap;gap:10px;margin:6px 0 8px;font-size:11.5px;color:var(--dim)}
  .legend span{display:inline-flex;align-items:center;gap:5px}
  .legend i{width:10px;height:10px;border-radius:2px;display:inline-block}
  svg{display:block;overflow:visible}
  .ax{fill:var(--dim);font-size:10.5px}
  .gl{stroke:var(--grid);stroke-width:1}
  .empty{color:var(--dim);padding:30px;text-align:center;font-size:13px}
  .bar:hover{opacity:.82}
  .mapax{fill:var(--dim);font-size:11px}
  .plc{fill:var(--place);font-size:10.5px}
  .maplbl{fill:var(--fg);font-size:11.5px;font-family:ui-monospace,SFMono-Regular,Menlo,monospace}
  table{width:100%;border-collapse:collapse;font-size:12.5px;margin-bottom:8px}
  th{color:var(--dim);font-weight:500;text-align:right;padding:4px 8px;
    border-bottom:1px solid var(--line);white-space:nowrap}
  td{text-align:right;padding:4px 8px;border-bottom:1px solid var(--grid);
    font-variant-numeric:tabular-nums;white-space:nowrap}
  th:first-child,td:first-child{text-align:left}
  td.l,th.l{text-align:left}
  td.wrap{white-space:normal;word-break:break-word;text-align:left}
  tr.click{cursor:pointer}
  tr.click:hover td{background:#1a212a}
  tr.on td{background:#182634}
  .mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace}
  .chip{display:inline-block;padding:1px 7px;border-radius:9px;font-size:11.5px;margin:1px 2px;
    background:var(--panel2);border:1px solid var(--line);color:var(--dim)}
  .chip.on{color:var(--fg);border-color:var(--good);background:#15281a}
  .chip.stale{color:var(--fg);border-color:var(--good);border-style:dashed}
  .chip.rx{color:var(--fg);border-color:var(--accent);background:#182634}
  .dimtxt{color:var(--dim)}
  a{color:var(--accent)}
  footer a{color:inherit}
"""

JS = r"""
const NS="http://www.w3.org/2000/svg";
const BAND_COLORS={2:"#8b98a5",3:"#6e7681",4:"#a5d6ff",5:"#a371f7",6:"#f778ba",8:"#d29922",10:"#db6d28",
  11:"#3fb950",13:"#4aa8ff",15:"#56d4dd",17:"#e3b341",21:"#ff7b72"};
function el(tag,attrs,txt){const e=document.createElementNS(NS,tag);
  for(const k in attrs)e.setAttribute(k,attrs[k]);if(txt!=null)e.textContent=txt;return e;}
function esc(s){return String(s==null?"":s).replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));}
function fmt(n){if(n==null)return "–";if(n>=1e6)return (n/1e6).toFixed(n<1e7?1:0)+"M";
  if(n>=1e3)return (n/1e3).toFixed(n<1e4?1:0)+"k";return ""+n;}
function hhmm(t){const d=new Date(t*1000);return String(d.getUTCHours()).padStart(2,"0")+":"+String(d.getUTCMinutes()).padStart(2,"0");}
function hms(t){return hhmm(t)+":"+String(new Date(t*1000).getUTCSeconds()).padStart(2,"0");}
function ymdhm(t){return new Date(t*1000).toISOString().slice(0,16).replace("T"," ")+"Z";}
function hourLabel(h){return String(new Date(h*1000).getUTCHours()).padStart(2,"0")+":00";}
function dayLabel(h){const d=new Date(h*1000);return (d.getUTCMonth()+1)+"/"+d.getUTCDate();}
function ago(sec){if(!sec)return "never";const s=Math.max(0,Math.floor(Date.now()/1000)-sec);
  if(s<90)return s+"s ago";if(s<5400)return Math.round(s/60)+"m ago";
  if(s<172800)return Math.round(s/3600)+"h ago";return Math.round(s/86400)+"d ago";}
function ll(lat,lon){return Math.abs(lat).toFixed(1)+(lat<0?"S ":"N ")+Math.abs(lon).toFixed(1)+(lon<0?"W":"E");}
function emptyMsg(host,t){host.innerHTML='<div class="empty">'+esc(t)+'</div>';}
function card(k,v,sub){return '<div class="card"><div class="k">'+k+'</div><div class="v">'+v+
  (sub?' <small>'+sub+'</small>':'')+'</div></div>';}
function q(name,def){const v=new URLSearchParams(location.search).get(name);return v==null?def:v;}
function setQ(obj){const p=new URLSearchParams(location.search);
  for(const k in obj){if(obj[k]==null||obj[k]==="")p.delete(k);else p.set(k,obj[k]);}
  history.replaceState(null,"",location.pathname+(p.toString()?"?"+p:""));}
function status(ok,text){document.getElementById("status").innerHTML=
  '<span class="dot"'+(ok?'':' style="background:var(--warn)"')+'></span>'+esc(text);}
async function getJSON(url){const r=await fetch(url);const d=await r.json();if(d.error)throw new Error(d.error);return d;}
function btnGroup(id,vals,cur,label,cb){const host=document.getElementById(id);
  host.innerHTML=vals.map(v=>'<button data-v="'+v+'"'+(String(v)===String(cur)?' class="on"':'')+'>'+label(v)+'</button>').join("");
  host.querySelectorAll("button").forEach(b=>b.onclick=()=>{host.querySelectorAll("button").forEach(x=>x.classList.remove("on"));
    b.classList.add("on");cb(b.dataset.v);});}

function stackedBars(host,rows,keys,colors){
  if(!rows.length){emptyMsg(host,"no data in this window");return;}
  const W=Math.max(300,host.clientWidth||900),H=200,padL=44,padB=22,padT=8;
  host.innerHTML="";const s=el("svg",{viewBox:"0 0 "+W+" "+H,width:W,height:H});host.appendChild(s);
  const iw=W-padL-6,ih=H-padB-padT;
  let max=0;rows.forEach(r=>{let t=0;keys.forEach(k=>t+=(r.vals[k]||0));if(t>max)max=t;});max=max||1;
  [0,.25,.5,.75,1].forEach(f=>{const y=padT+ih-ih*f;
    s.appendChild(el("line",{x1:padL,y1:y,x2:W,y2:y,class:"gl"}));
    s.appendChild(el("text",{x:padL-6,y:y+3,"text-anchor":"end",class:"ax"},fmt(Math.round(max*f))));});
  const bw=iw/rows.length,bar=Math.max(1,bw*0.82);
  rows.forEach((r,i)=>{const x=padL+i*bw+(bw-bar)/2;let acc=0;
    keys.forEach(k=>{const v=r.vals[k]||0;if(!v)return;const hh=ih*v/max,y=padT+ih-acc-hh;acc+=hh;
      const rc=el("rect",{x:x,y:y,width:bar,height:hh,fill:colors[k]||"#888",class:"bar"});
      rc.appendChild(el("title",null,r.label+" · "+k+" MHz: "+v));s.appendChild(rc);});
    if(rows.length<=26||i%Math.ceil(rows.length/16)===0)
      s.appendChild(el("text",{x:x+bar/2,y:H-6,"text-anchor":"middle",class:"ax"},r.tick));});
}

// ---- the world map: Natural Earth outlines (/map.json), equirectangular,
// framed on what it is given. When the points straddle the date line (the
// Pacific stations), the frame runs across it: longitudes are taken in
// [lo0, lo0+360), and the outlines are drawn shifted a turn either way.
let OUT=null,OUTP=[];const mapWaiters=[];
const OUTSTYLE={land:["var(--land)","var(--coast)",.8],lake:["var(--water)","var(--coast)",.6],
  border:["none","var(--border)",.7]};
fetch("/map.json?v=__MAP_V__").then(r=>r.json()).then(d=>{const qq=d.q;OUT={};
  for(const k of Object.keys(OUTSTYLE))OUT[k]=(d.layers[k]||[]).map(e=>{const p=new Float32Array(e.length);
    let x=e[0],y=e[1],b=[x,y,x,y];p[0]=x/qq;p[1]=y/qq;
    for(let i=2;i<e.length;i+=2){x+=e[i];y+=e[i+1];p[i]=x/qq;p[i+1]=y/qq;
      if(x<b[0])b[0]=x;if(x>b[2])b[2]=x;if(y<b[1])b[1]=y;if(y>b[3])b[3]=y;}
    return {p,b:b.map(v=>v/qq)};});
  OUTP=(d.places||[]).filter(p=>p[2]<=3).map(p=>({lon:p[0]/qq,lat:p[1]/qq,r:p[2],n:p[3]}));
  mapWaiters.forEach(f=>f());}).catch(()=>{});
function onMap(f){mapWaiters.push(f);}

// The frame for a set of [lat,lon]: the smallest longitude span that holds
// them all (the widest gap between them is left out), padded, at least `min`
// degrees each way.
function frame(pts,min){
  min=min||30;
  if(!pts.length)return {lo0:-180,lo1:180,la0:-60,la1:80};
  const lons=pts.map(p=>((p[1]+540)%360)-180).sort((a,b)=>a-b);
  let gap=lons[0]+360-lons[lons.length-1],start=lons[0];
  for(let i=1;i<lons.length;i++){const g=lons[i]-lons[i-1];if(g>gap){gap=g;start=lons[i];}}
  let lo0=start,lo1=start+360-gap;
  let la0=Math.min(...pts.map(p=>p[0])),la1=Math.max(...pts.map(p=>p[0]));
  const pad=Math.max(4,(lo1-lo0)*0.06);lo0-=pad;lo1+=pad;la0-=pad*0.8;la1+=pad*0.8;
  if(lo1-lo0<min){const c=(lo0+lo1)/2;lo0=c-min/2;lo1=c+min/2;}
  if(la1-la0<min*0.55){const c=(la0+la1)/2;la0=c-min*0.275;la1=c+min*0.275;}
  if(lo1-lo0>360){lo0=-180;lo1=180;}
  la0=Math.max(-85,la0);la1=Math.min(88,la1);
  return {lo0,lo1,la0,la1};
}
// Draws the background and grid; returns {s,X,Y,P,W,H,sc}: P(lat,lon) -> [x,y].
function worldMap(host,fr,opts){
  opts=opts||{};
  const {lo0,lo1,la0,la1}=fr;
  const mid=(la0+la1)/2,k=Math.max(0.35,Math.cos(mid*Math.PI/180));
  const W=Math.max(280,host.clientWidth||900);
  const H=Math.round(Math.max(opts.minH||260,Math.min(opts.maxH||560,W*(la1-la0)/((lo1-lo0)*k))));
  const sc=Math.min(W/((lo1-lo0)*k),H/(la1-la0));
  const ox=(W-(lo1-lo0)*k*sc)/2,oy=(H-(la1-la0)*sc)/2;
  const U=lo=>{let x=lo;while(x<lo0-1e-9)x+=360;while(x>=lo0+360)x-=360;return x;};
  const X=lo=>(lo-lo0)*k*sc+ox,Y=la=>(la1-la)*sc+oy;
  const P=(la,lo)=>[X(U(lo)),Y(la)];
  host.innerHTML="";const s=el("svg",{viewBox:"0 0 "+W+" "+H,width:W,height:H});host.appendChild(s);
  s.appendChild(el("rect",{x:0,y:0,width:W,height:H,fill:"var(--water)",stroke:"var(--line)"}));
  const cp=el("clipPath",{id:"clip"+(host.id||"m")});cp.appendChild(el("rect",{x:0,y:0,width:W,height:H}));s.appendChild(cp);
  const g=el("g",{"clip-path":"url(#clip"+(host.id||"m")+")","pointer-events":"none"});s.appendChild(g);
  const vlo0=lo0-ox/(k*sc),vlo1=vlo0+W/(k*sc),vla1=la1+oy/sc,vla0=vla1-H/sc;
  if(OUT){for(const kk in OUTSTYLE){let d="";const ring=OUTSTYLE[kk][0]!=="none";
    for(const sh of [-360,0,360])for(const l of OUT[kk]){const b=l.b,p=l.p;
      if(b[2]+sh<vlo0||b[0]+sh>vlo1||b[3]<vla0||b[1]>vla1)continue;
      d+="M"+X(p[0]+sh).toFixed(1)+" "+Y(p[1]).toFixed(1);
      for(let i=2;i<p.length;i+=2)d+="L"+X(p[i]+sh).toFixed(1)+" "+Y(p[i+1]).toFixed(1);
      if(ring)d+="Z";}
    if(d)g.appendChild(el("path",{d:d,fill:OUTSTYLE[kk][0],"fill-rule":"evenodd",stroke:OUTSTYLE[kk][1],
      "stroke-width":OUTSTYLE[kk][2],"stroke-linejoin":"round"}));}}
  const span=vlo1-vlo0,step=span>200?60:span>90?30:span>40?10:5;
  for(let v=Math.ceil(vlo0/step)*step;v<=vlo1;v+=step){const lon=((v+540)%360)-180;
    g.appendChild(el("line",{x1:X(v),y1:0,x2:X(v),y2:H,class:"gl","stroke-opacity":.5}));
    s.appendChild(el("text",{x:X(v)+3,y:H-5,class:"mapax"},Math.abs(lon)+(lon<0?"W":lon>0?"E":"")));}
  for(let v=Math.ceil(vla0/step)*step;v<=vla1;v+=step){
    g.appendChild(el("line",{x1:0,y1:Y(v),x2:W,y2:Y(v),class:"gl","stroke-opacity":.5}));
    s.appendChild(el("text",{x:3,y:Y(v)-3,class:"mapax"},Math.abs(v)+(v<0?"S":v>0?"N":"")));}
  if(opts.places!==false&&OUTP.length){let n=0;
    for(const p of OUTP){if(p.r>(span>150?0:span>60?1:3))continue;const [x,y]=P(p.lat,p.lon);
      if(x<4||x>W-60||y<10||y>H-14)continue;
      g.appendChild(el("circle",{cx:x,cy:y,r:1.5,fill:"var(--place)"}));
      g.appendChild(el("text",{x:x+3,y:y+3.5,class:"plc"},p.n));if(++n>=40)break;}}
  return {s,X,Y,P,U,W,H,sc,k};
}
// A great-circle path from a to b ([lat,lon]) as an SVG path in map m,
// continuous across the date line.
function gcPath(m,a,b,n){
  n=n||48;const r=Math.PI/180;
  const [p1,l1,p2,l2]=[a[0]*r,a[1]*r,b[0]*r,b[1]*r];
  const d=2*Math.asin(Math.sqrt(Math.sin((p2-p1)/2)**2+Math.cos(p1)*Math.cos(p2)*Math.sin((l2-l1)/2)**2));
  const pts=[];
  for(let i=0;i<=n;i++){const f=i/n;
    if(d<1e-6){pts.push([a[0],a[1]]);continue;}
    const A=Math.sin((1-f)*d)/Math.sin(d),B=Math.sin(f*d)/Math.sin(d);
    const x=A*Math.cos(p1)*Math.cos(l1)+B*Math.cos(p2)*Math.cos(l2);
    const y=A*Math.cos(p1)*Math.sin(l1)+B*Math.cos(p2)*Math.sin(l2);
    const z=A*Math.sin(p1)+B*Math.sin(p2);
    pts.push([Math.atan2(z,Math.hypot(x,y))/r,Math.atan2(y,x)/r]);}
  let prev=m.U(pts[0][1]),d2="M"+m.X(prev).toFixed(1)+" "+m.Y(pts[0][0]).toFixed(1);
  for(let i=1;i<pts.length;i++){let lo=pts[i][1];while(lo-prev>180)lo-=360;while(lo-prev<-180)lo+=360;prev=lo;
    d2+="L"+m.X(lo).toFixed(1)+" "+m.Y(pts[i][0]).toFixed(1);}
  return d2;
}
// Solar day/night grayline terminator at UTC epoch seconds `tSec`.
function drawGrayline(m,tSec){
  const dt=new Date((tSec||Date.now()/1000)*1000);
  const start=Date.UTC(dt.getUTCFullYear(),0,1);
  const doy=(dt-start)/86400000+1;
  const g=2*Math.PI*(doy-1)/365.2422;
  const decl=0.006918-0.399912*Math.cos(g)+0.070257*Math.sin(g)-0.006758*Math.cos(2*g)+0.000907*Math.sin(2*g);
  const eqMin=229.18*(0.000075+0.001868*Math.cos(g)-0.032077*Math.sin(g)-0.014615*Math.cos(2*g)-0.040849*Math.sin(2*g));
  const utcMin=dt.getUTCHours()*60+dt.getUTCMinutes()+dt.getUTCSeconds()/60;
  const subLon=180-(utcMin+eqMin)/4;
  const td=Math.tan(decl),nightPole=decl>=0?-88:88;
  const grp=el("g",{"clip-path":"url(#clip"+(m.s.parentNode.id||"m")+")","pointer-events":"none"});
  for(const sh of [-360,0,360]){
    let pts=[],line="";
    for(let lo=-180;lo<=180;lo+=4){
      const ha=(lo-subLon)*Math.PI/180;
      const lat=Math.abs(td)<1e-4?(Math.cos(ha)>=0?88:-88):Math.atan(-Math.cos(ha)/td)*180/Math.PI;
      const x=m.X(lo+sh),y=m.Y(Math.max(-88,Math.min(88,lat)));
      pts.push([x,y]);line+=(lo===-180?"M":"L")+x.toFixed(1)+" "+y.toFixed(1);
    }
    const yPole=m.Y(nightPole);
    const poly=line+"L"+pts[pts.length-1][0].toFixed(1)+" "+yPole.toFixed(1)+"L"+pts[0][0].toFixed(1)+" "+yPole.toFixed(1)+"Z";
    grp.appendChild(el("path",{d:poly,fill:"#05070c","fill-opacity":.32,stroke:"none"}));
    grp.appendChild(el("path",{d:line,fill:"none",stroke:"#e3b341","stroke-opacity":.45,"stroke-width":1.1,"stroke-dasharray":"4 3"}));
  }
  m.s.appendChild(grp);
}
"""


def page(title, path, body, script, sub=""):
    nav = "".join('<a href="%s"%s>%s</a>' % (p, ' class="on"' if p == path else "", n) for p, n in PAGES)
    return ("""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>%s · HFDL Observatory</title>
<style>%s</style></head>
<body>
<header>
  <h1>HFDL Observatory</h1><span class="sub">%s</span>
  <nav class="nav">%s</nav>
  <span class="spacer"></span>
  <span class="status" id="status"></span>
</header>
<main>
%s
</main>
<script>%s
%s
</script>
</body></html>
""" % (title, CSS, sub, nav, body, JS, script))
