# Copyright (c) 2026 Mike Brown
# SPDX-License-Identifier: GPL-3.0-or-later
"""The pages: HTML and script, over the JSON from api.py."""

import ui

# ---------------------------------------------------------------- overview
OVERVIEW = ui.page("Overview", "/", r"""
<div class="controls" style="margin-bottom:14px"><span class="dimtxt" style="font-size:12px">window</span>
  <span class="controls" id="win"></span></div>
<div class="cards" id="cards"></div>
<div class="panel" id="swxpanel" style="display:none;padding:9px 14px"><div id="swx"></div></div>
<div class="grid">
  <div>
    <div class="panel"><h2>Ground stations and aircraft <span class="hint" id="maphint"></span></h2>
      <div class="legend"><span><i style="background:#3fb950"></i>station heard here</span>
        <span><i style="background:#4aa8ff"></i>station on the air (listed in squitters)</span>
        <span><i style="background:#5a6878"></i>not heard</span>
        <span><i style="background:#e6edf3;border-radius:50%"></i>aircraft position</span>
        <span><i style="background:#f778ba;transform:rotate(45deg)"></i>this receiver</span>
        <span><i style="background:#e3b341"></i>solar grayline</span></div>
      <div id="map"></div><div class="note" id="mapnote"></div></div>
    <div class="panel" id="wsprpanel" style="display:none"><h2>Bands open toward each ground station
      <span class="hint" id="wsprhint"></span></h2><div id="wspr"></div><div class="note" id="wsprnote"></div></div>
    <div class="panel"><h2>PDUs per hour, by band <span class="hint">decoded, CRC good</span></h2>
      <div class="legend" id="bandlegend"></div><div id="perhour"></div>
      <div id="kpstrip"></div><div class="note" id="kpnote" style="display:none"></div></div>
  </div>
  <div>
    <div class="panel"><h2>Receiver <span class="hint" id="rxage"></span></h2>
      <div class="controls" id="rxctl" style="margin-bottom:8px;display:none">
        <span class="dimtxt" style="font-size:12px">band</span>
        <button type="button" id="rxauto" style="padding:2px 9px">Auto</button>
        <button type="button" id="rxman" style="padding:2px 9px">Manual</button>
        <select id="rxband" style="padding:2px 6px;color:var(--fg);display:none" title="Select manual HFDL band"></select>
        <span id="rxsw" class="chip" style="display:none;border-color:var(--warn);color:var(--warn)">switching…</span>
      </div>
      <div id="rx"></div></div>
    <div class="panel"><h2>Live <span class="hint">newest PDUs, from the archive</span></h2><div id="live" style="max-height:640px;overflow-y:auto"></div></div>
  </div>
</div>
<div class="panel"><h2>Ground stations <span class="hint">heard in the window; on-air frequencies from the newest squitter listing each</span></h2>
  <div id="stations"></div></div>
<div class="panel"><h2>Channels <span class="hint">SNR in dB; listened = hours the receiver was on the channel</span></h2>
  <div id="channels"></div></div>
""", r"""
let HOURS=+q("hours",24),DATA=null,RX_TARGET=null,RX_POLL=null,RX_BANDS_KEY="";
btnGroup("win",[1,6,24,72,168,720],HOURS,v=>v<48?v+"h":(v/24)+"d",v=>{HOURS=+v;setQ({hours:v});load();});
async function setBand(mode,band){
  const tm=mode==="auto"?"auto":"fixed";
  RX_TARGET={mode:tm,band:tm==="fixed"?+band:null,until:Date.now()+15000};
  if(DATA)render(DATA);
  try{
    const r=await fetch("/api/receiver/band",{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({mode,band:tm==="fixed"?+band:null})});
    const res=await r.json();
    if(!r.ok||res.error)throw new Error(res.error||("HTTP "+r.status));
    status(true,tm==="auto"?"switching receiver to Auto…":"switching receiver to "+band+" MHz…");
    clearInterval(RX_POLL);
    RX_POLL=setInterval(load,1000);
    setTimeout(load,400);
  }catch(e){
    RX_TARGET=null;clearInterval(RX_POLL);RX_POLL=null;
    status(false,"band switch failed: "+e.message);
    if(DATA)render(DATA);
  }
}
document.getElementById("rxauto").onclick=()=>setBand("auto",null);
document.getElementById("rxman").onclick=()=>{
  const rx=DATA&&DATA.receiver;
  const cur=(RX_TARGET&&RX_TARGET.band!=null)?RX_TARGET.band:(rx&&rx.band)||10;
  const isAuto=RX_TARGET?RX_TARGET.mode==="auto":(rx&&rx.mode==="auto");
  if(isAuto)setBand("manual",cur);
};
document.getElementById("rxband").onchange=e=>{
  const b=+e.target.value;
  e.target.blur();
  if(b)setBand("manual",b);
};
const KIND_COLORS={squitter:"#4aa8ff",acars:"#3fb950",position:"#e3b341",logon:"#a371f7",lpdu:"#8b98a5",damaged:"#f85149"};
// ---- WSPR: paths between this receiver's area and each ground station's, by band
function drawWsprTable(w){
  const panel=document.getElementById("wsprpanel");
  if(!w){panel.style.display="none";return;}
  panel.style.display="";
  document.getElementById("wsprhint").textContent="WSPR beacons, last "+w.window_min+" min, "+ago(w.t)+
    (w.error?" (wspr.live not answering since)":"");
  const box=document.getElementById("wspr"),note=document.getElementById("wsprnote");
  if(w.no_station){box.innerHTML='<div class="empty">set --station LAT,LON to see which bands are open from here</div>';
    note.textContent="";return;}
  const FEW=30,cur=w.current;
  let h='<table><tr><th class="l">station</th><th>km</th>'+w.bands.map(b=>'<th title="HFDL '+b.hfdl.join(", ")+' MHz"'+
    (b.code===cur?' style="color:var(--fg);border-bottom:2px solid var(--accent)"':'')+'>'+b.name+
    '<br><span class="dimtxt" style="font-weight:normal">'+b.hfdl.join(",")+' MHz</span></th>').join("")+'</tr>';
  for(const r of w.rows){
    const few=r.nearby<FEW;
    h+='<tr'+(few?' style="opacity:.45"':'')+'><td class="l">'+esc(r.name)+'</td><td>'+r.km+'</td>';
    for(const b of w.bands){const c=r.cells[b.code],on=b.code===cur?';background:#1a2230':'';
      if(c===null){h+='<td class="dimtxt" style="text-align:center'+on+'" title="no '+b.hfdl.join("/")+' MHz frequency at this station">·</td>';continue;}
      if(few&&!c[0]){h+='<td class="dimtxt" style="text-align:center'+on+'" title="too few WSPR stations near '+esc(r.name)+' to tell">?</td>';continue;}
      const n=c[0],col=n>=w.open?"var(--good)":n>0?"var(--warn)":"";
      h+='<td style="text-align:center'+on+(col?';color:'+col:'')+'" title="'+(n?n+" WSPR paths, mean SNR "+c[1]+" dB":"no WSPR paths")+
        " between here and "+esc(r.name)+'">'+(n?(n>=w.open?"open ":"weak ")+n:"–")+'</td>';}
    h+='</tr>';}
  box.innerHTML=h+'</table>';
  note.textContent="Paths of 1000 km or more in the amateur band nearest each HFDL band, with one end within "+
    w.rx_km+" km of this receiver and the other within "+w.near_km+" km of the ground station: open is "+w.open+
    " or more in "+w.window_min+" min. Faded rows have too few WSPR stations nearby to tell; · means the station has no frequency in that band."+
    (cur?" The underlined column is the band the receiver is on.":"");
}
function drawMap(){
  if(!DATA)return;const d=DATA,host=document.getElementById("map");
  const st=d.stations.filter(s=>s.lat!=null),rx=d.station;
  const heard=st.filter(s=>s.heard);
  const pts=(heard.length?heard:st).map(s=>[s.lat,s.lon]).concat(d.positions.map(p=>[p.lat,p.lon]));
  if(rx)pts.push([rx.lat,rx.lon]);
  const m=worldMap(host,frame(pts,60),{maxH:520});
  drawGrayline(m,d.now);
  const byId={};st.forEach(s=>byId[s.id]=s);
  // receiver -> stations heard: the HF paths this receiver measured
  if(rx)heard.forEach(s=>m.s.appendChild(el("path",{d:gcPath(m,[rx.lat,rx.lon],[s.lat,s.lon]),fill:"none",
    stroke:"#3fb950","stroke-opacity":.55,"stroke-width":1.4,"stroke-dasharray":"5 4"})));
  // aircraft -> the station it was talking to
  d.positions.forEach(p=>{const g=byId[p.gs];if(!g)return;
    m.s.appendChild(el("path",{d:gcPath(m,[p.lat,p.lon],[g.lat,g.lon],24),fill:"none",stroke:"#4aa8ff","stroke-opacity":.18,"stroke-width":1}));});
  d.positions.forEach(p=>{const [x,y]=m.P(p.lat,p.lon);
    const c=el("circle",{cx:x,cy:y,r:2.6,fill:"#e6edf3","fill-opacity":.85});
    c.appendChild(el("title",null,(p.flight||p.key||"?")+(p.reg?" "+p.reg:"")+" at "+ll(p.lat,p.lon)+", "+ago(p.t)+
      " ("+p.src+")"+(byId[p.gs]?" → "+byId[p.gs].short:"")));m.s.appendChild(c);});
  st.forEach(s=>{const [x,y]=m.P(s.lat,s.lon),on=!!s.heard,air=s.net&&(d.now-s.net.last)<6*3600;
    if(x<0||x>m.W||y<0||y>m.H)return;
    const r=el("rect",{x:x-5,y:y-5,width:10,height:10,rx:2,fill:on?"#3fb950":air?"#4aa8ff":"#5a6878",
      stroke:"#0e1116","stroke-width":1});
    r.appendChild(el("title",null,s.name+(s.km!=null?", "+fmt(s.km)+" km":"")+(on?": heard, "+s.heard.spdus+
      " squitters, best "+s.heard.best_snr+" dB":": not heard")));m.s.appendChild(r);
    m.s.appendChild(el("text",{x:x+8,y:y+4,class:"maplbl","fill-opacity":on?1:.55},s.short));});
  if(rx){const [x,y]=m.P(rx.lat,rx.lon);
    m.s.appendChild(el("rect",{x:x-5,y:y-5,width:10,height:10,fill:"#f778ba",transform:"rotate(45 "+x+" "+y+")"}));}
  document.getElementById("mapnote").textContent=heard.length+" of "+st.length+" ground stations heard, "+
    d.positions.length+" aircraft positions"+(rx?"":" · set --station LAT,LON to draw this receiver and its paths");
}
onMap(drawMap);
// ---- space weather (NOAA SWPC, through spacewx.py): a line of levels, and Kp under the chart
const KP_COL=k=>k>=5?"#f85149":k>=4?"var(--warn)":"var(--good)";
function swxChip(text,level,title){
  const col=level>=3?"#f85149":level>=1?"var(--warn)":"";
  return '<span class="chip" title="'+esc(title||"")+'"'+(col?' style="color:'+col+';border-color:'+col+'"':"")+'>'+text+'</span>';}
function drawSpaceWx(sw,rows){
  const n=sw.now,panel=document.getElementById("swxpanel");
  if(!n){panel.style.display="none";}
  else{panel.style.display="";
    const sc=(k,txt)=>swxChip(k+n[k],n[k]>=3?3:n[k],txt);
    let h='<span class="dimtxt" style="font-size:12px;margin-right:6px">space weather</span>';
    if(n.kp!=null)h+=swxChip("Kp "+n.kp.toFixed(1)+" "+n.kp_word,n.kp>=5?3:n.kp>=4?1:0,
      "planetary K index (0-9), the newest 3-hour value or the minute estimate if higher"+
      (n.kp_minute!=null?" (minute estimate "+n.kp_minute.toFixed(2)+")":"")+": 5 and up is a geomagnetic storm");
    h+=sc("G","geomagnetic storm (0-5): the highest usable frequency falls, high-latitude paths first")+
       sc("R","radio blackout (0-5): flares black out HF on the sunlit side, lowest frequencies first")+
       sc("S","solar radiation storm (0-5): polar paths close");
    if(n.flare)h+=swxChip("X-ray "+n.flare+(n.flare_max6h&&n.flare_max6h!==n.flare?" (6 h max "+n.flare_max6h+")":""),
      n.R?Math.min(3,n.R):0,"GOES 0.1-0.8 nm flux: A and B quiet, C small, M and X flares");
    if(n.protons!=null)h+=swxChip("protons "+(n.protons<10?n.protons.toFixed(1):fmt(Math.round(n.protons)))+" pfu",
      n.S?Math.min(3,n.S):0,"GOES >=10 MeV protons; 10 pfu and up is a radiation storm");
    const stale=n.age>1800;
    h+='<span class="dimtxt" style="font-size:11.5px;margin-left:6px'+(stale?';color:var(--warn)':'')+'">NOAA SWPC, '+
      ago(n.t)+(n.errors?" · some feeds failed":"")+'</span>';
    document.getElementById("swx").innerHTML=h;}
  // Kp for each hour of the chart, from the 3-hour value that covers it; a mark where a flare reached M
  const host=document.getElementById("kpstrip"),note=document.getElementById("kpnote"),kp=sw.kp3h||[];
  if(!kp.length||!rows.length){host.innerHTML="";note.style.display="none";return;}
  const flare={};(sw.xray_hour||[]).forEach(([h,x])=>flare[h]=x);
  const W=Math.max(300,host.clientWidth||900),H=44,padL=44,padT=4,ih=H-padT-2,iw=W-padL-6;
  host.innerHTML="";const s=el("svg",{viewBox:"0 0 "+W+" "+H,width:W,height:H});host.appendChild(s);
  s.appendChild(el("text",{x:padL-6,y:padT+ih/2+4,"text-anchor":"end",class:"ax"},"Kp"));
  [5,9].forEach(v=>{const y=padT+ih-ih*v/9;s.appendChild(el("line",{x1:padL,y1:y,x2:W,y2:y,class:"gl"}));});
  const bw=iw/rows.length,bar=Math.max(1,bw*0.82);let shown=0;
  rows.forEach((r,i)=>{const e=kp.filter(([t])=>t<=r.h&&r.h<t+3*3600).pop();if(!e)return;shown++;
    const v=e[1],hh=Math.max(1.5,ih*v/9),x=padL+i*bw+(bw-bar)/2;
    const rc=el("rect",{x:x,y:padT+ih-hh,width:bar,height:hh,fill:KP_COL(v),"fill-opacity":.75});
    rc.appendChild(el("title",null,r.label+" · Kp "+v.toFixed(2)));s.appendChild(rc);
    const fx=flare[r.h];if(fx&&fx>=1e-5){const m=el("rect",{x:x,y:padT,width:bar,height:3,fill:fx>=1e-4?"#f85149":"var(--warn)"});
      m.appendChild(el("title",null,r.label+" · flare "+(fx>=1e-4?"X"+(fx/1e-4).toFixed(1):"M"+(fx/1e-5).toFixed(1))+" (6 h max)"));s.appendChild(m);}});
  note.style.display="";note.textContent=shown?"Kp each 3 hours (NOAA): green quiet, amber active (4), red storm (5+); "+
    "a bar on top marks an M or X flare":"no Kp recorded for this window yet";
}
function render(d){
  DATA=d;const t=d.totals,good=t.pdus-t.errs;
  document.getElementById("cards").innerHTML=
    card("PDUs",fmt(good),t.errs?(Math.round(100*t.errs/t.pdus)+"% failed CRC"):"")+
    card("Squitters",fmt(t.spdus))+
    card("Stations heard",d.gs_heard,"of "+d.stations.length)+
    card("Aircraft",fmt(d.aircraft))+
    card("ACARS",fmt(t.acars))+
    card("Positions",fmt(t.pos))+
    card("Logons",fmt(t.logons));
  // per hour by band
  const bands=[...new Set(d.series.flatMap(r=>Object.keys(r.bands)))].sort((a,b)=>a-b);
  document.getElementById("bandlegend").innerHTML=bands.map(b=>'<span><i style="background:'+(BAND_COLORS[b]||"#888")+'"></i>'+b+' MHz</span>').join("");
  const byDay=d.hours>48;const rows=[];
  for(let h=Math.floor((d.now-d.hours*3600)/3600)*3600;h<=d.now;h+=3600){
    const r=d.series.find(x=>x.hour===h);rows.push({h:h,label:ymdhm(h),tick:byDay?dayLabel(h):hourLabel(h),vals:r?r.bands:{}});}
  stackedBars(document.getElementById("perhour"),rows,bands,BAND_COLORS);
  drawSpaceWx(d.spacewx||{},rows);
  drawWsprTable(d.wspr);
  // receiver
  const rx=d.receiver,rxh=document.getElementById("rx"),rxctl=document.getElementById("rxctl");
  if(RX_TARGET&&rx){
    const matched=rx.mode===RX_TARGET.mode&&(RX_TARGET.mode==="auto"||rx.band===RX_TARGET.band);
    if(matched||Date.now()>RX_TARGET.until){RX_TARGET=null;clearInterval(RX_POLL);RX_POLL=null;}
  }
  if(!rx){rxctl.style.display="none";rxh.innerHTML='<div class="empty">no receiver.json in the archive: is hfdl-receiver running?</div>';}
  else{const stale=rx.age>600;
    document.getElementById("rxage").innerHTML=stale?'<span style="color:var(--warn)">status '+ago(rx.written)+'</span>':"status "+ago(rx.written);
    const ls=Object.entries(rx.last_squitter||{}).sort((a,b)=>b[1]-a[1]);
    const name=id=>{const s=d.stations.find(x=>x.id==id);return s?s.short:"GS "+id;};
    const decName=rx.decoder||"hfdl-rx";
    const decVer=rx.decoder_version||rx.dumphfdl_version||"?";
    const dwellLeft=rx.dwell_ends?Math.max(0,rx.dwell_ends-d.now):null;
    const cs=rx.channel_stats||{};
    const chHtml=(rx.channels||[]).map(f=>{
      const st=cs[Number(f).toFixed(1)];
      if(!st)return '<span class="chip">'+f+'</span>';
      const snr=Math.max(0,st.power_dbfs-st.noise_dbfs);
      const pct=Math.min(100,Math.max(6,Math.round((st.noise_dbfs+125)*2.2)));
      const col=snr>=3?"var(--good)":"#4aa8ff";
      return '<span class="chip" title="'+f+' kHz · noise '+st.noise_dbfs+' dBFS · pwr '+st.power_dbfs+' dBFS · peak '+st.peak_dbfs+' dBFS">'+
        f+' <span class="dimtxt">'+st.noise_dbfs.toFixed(0)+'</span>'+
        '<span style="display:inline-block;width:22px;height:5px;background:#1e2633;border-radius:2px;vertical-align:middle;margin-left:3px;overflow:hidden">'+
        '<span style="display:block;height:100%;width:'+pct+'%;background:'+col+'"></span></span></span>';
    }).join("");
    // Update persistent Auto/Manual control bar in-place (never destroys the <select>)
    if(rx.mode==="file"){rxctl.style.display="none";}
    else{
      rxctl.style.display="";
      const effMode=RX_TARGET?RX_TARGET.mode:(rx.mode==="auto"?"auto":"fixed");
      const effBand=(RX_TARGET&&RX_TARGET.band!=null)?RX_TARGET.band:rx.band;
      const isAuto=effMode==="auto";
      document.getElementById("rxauto").className=isAuto?"on":"";
      document.getElementById("rxman").className=isAuto?"":"on";
      document.getElementById("rxsw").style.display=RX_TARGET?"":"none";
      const avail=(d.available_bands||[]).slice().sort((a,b)=>b.band-a.band);
      const selB=document.getElementById("rxband");
      const bKey=avail.map(b=>b.band+":"+b.n_ch).join(",");
      if(bKey!==RX_BANDS_KEY){
        RX_BANDS_KEY=bKey;
        selB.innerHTML=avail.map(b=>'<option value="'+b.band+'">'+b.band+' MHz ('+b.n_ch+' ch)</option>').join("");
      }
      selB.style.display=(!isAuto&&avail.length)?"":"none";
      if(document.activeElement!==selB&&effBand!=null)selB.value=String(effBand);
    }
    rxh.innerHTML='<table>'+
      '<tr><td>band</td><td><b>'+(rx.band||"?")+' MHz</b> '+(rx.mode==="auto"?'<span class="chip rx">auto</span>':'<span class="chip">manual</span>')+
        (rx.band_reason&&rx.band_reason!=="manual"?' <span class="dimtxt">('+esc(rx.band_reason)+')</span>':"")+'</td></tr>'+
      '<tr><td>centre</td><td class="mono">'+rx.centre_khz+' kHz'+(rx.source?' <span class="dimtxt">('+esc(rx.source)+')</span>':"")+'</td></tr>'+
      '<tr><td>on this band since</td><td>'+(rx.since?hhmm(rx.since)+"Z ("+ago(rx.since)+")":"–")+
        (dwellLeft!=null?' · next check in '+Math.ceil(dwellLeft/60)+'m':"")+'</td></tr>'+
      '<tr><td>PDUs this band / total</td><td>'+fmt(rx.pdus_band||0)+' / '+fmt(rx.pdus_total||0)+'</td></tr>'+
      '<tr><td>last PDU</td><td>'+ago(rx.last_pdu)+'</td></tr>'+
      '<tr><td>restarts</td><td>'+rx.restarts+'</td></tr>'+
      '<tr><td>version</td><td class="mono">'+esc(rx.version)+'</td></tr>'+
      '<tr><td>decoder</td><td class="mono">'+esc(decName)+' '+esc(decVer)+'</td></tr></table>'+
      '<div class="note">channels (noise dBFS): '+chHtml+'</div>'+
      '<div class="note">squitters this band: '+(ls.length?ls.map(([g,t])=>'<span class="chip on">'+esc(name(g))+' '+ago(t)+'</span>').join(""):
        'none yet (ground stations squitter every 32 s: minutes without one means the band is closed here)')+'</div>';
  }
  // live
  const lv=document.getElementById("live");
  lv.innerHTML=d.live.length?'<table>'+d.live.slice(0,25).map(x=>'<tr><td class="mono">'+hms(x.t)+'</td><td>'+x.freq+
    '</td><td>'+(x.snr==null?"":x.snr.toFixed(0))+'</td><td class="l"><span class="chip" style="color:'+(KIND_COLORS[x.kind]||"")+'">'+x.kind+
    '</span></td><td class="wrap" style="font-size:11.5px">'+esc(x.who)+(x.what?' · '+esc(x.what):"")+'</td></tr>').join("")+'</table>'
    :'<div class="empty">nothing in the archive yet</div>';
  // stations
  const sts=d.stations.slice().sort((a,b)=>(b.heard?b.heard.spdus+b.heard.up:-1)-(a.heard?a.heard.spdus+a.heard.up:-1)||a.id-b.id);
  document.getElementById("stations").innerHTML='<table><tr><th>station</th><th>id</th><th>distance</th><th>squitters</th><th>uplinks</th>'+
    '<th>best SNR</th><th>mean skew</th><th>last heard</th><th class="l">heard on</th><th class="l">on the air (as of)</th></tr>'+
    sts.map(s=>{const h=s.heard,n=s.net;return '<tr><td>'+esc(s.name)+'</td><td>'+s.id+'</td><td>'+(s.km!=null?fmt(s.km)+" km":"–")+
      '</td><td>'+(h?h.spdus:"")+'</td><td>'+(h?h.up:"")+'</td><td>'+(h&&h.best_snr!=null?h.best_snr.toFixed(1):"")+
      '</td><td class="mono">'+(h&&h.skew_hz!=null?(h.skew_hz>=0?"+":"")+h.skew_hz.toFixed(1)+" Hz":"")+
      '</td><td>'+(h?ago(h.last):"")+'</td><td class="l">'+(h?h.freqs.sort((a,b)=>a-b).map(f=>'<span class="chip on">'+f+'</span>').join(""):"")+
      '</td><td class="l">'+(n?n.freqs.map(f=>'<span class="chip">'+f+'</span>').join("")+' <span class="dimtxt">'+ago(n.last)+'</span>':"")+'</td></tr>';}).join("")+'</table>';
  // channels
  const ch=d.channels.slice().sort((a,b)=>a.freq-b.freq);
  const nm=id=>{const s=d.stations.find(x=>x.id==id);return s?s.short:id;};
  document.getElementById("channels").innerHTML=ch.length?'<table><tr><th>kHz</th><th>band</th><th class="l">assigned to</th><th>listened</th><th>noise</th><th>PDUs</th>'+
    '<th>CRC fail</th><th>squitters</th><th>up</th><th>down</th><th>ACARS</th><th>pos</th><th>SNR p10/50/90</th><th>300/600/1200/1800 bps</th></tr>'+
    ch.map(c=>'<tr><td class="mono">'+c.freq+'</td><td>'+c.band+'</td><td class="l">'+c.gs.map(nm).join(", ")+'</td><td>'+(c.listen_h?c.listen_h+"h":"–")+
      '</td><td class="mono">'+(c.noise_dbfs!=null?c.noise_dbfs.toFixed(0)+" dB":"–")+
      '</td><td>'+fmt((c.pdus||0)-(c.errs||0))+'</td><td>'+(c.pdus?Math.round(100*c.errs/c.pdus)+"%":"")+'</td><td>'+(c.spdus||"")+
      '</td><td>'+(c.up||"")+'</td><td>'+(c.down||"")+'</td><td>'+(c.acars||"")+'</td><td>'+(c.pos||"")+
      '</td><td>'+(c.snr_p50==null?"":c.snr_p10+" / <b>"+c.snr_p50+"</b> / "+c.snr_p90)+'</td><td>'+
      (c.pdus?[c.b300,c.b600,c.b1200,c.b1800].map(x=>x||0).join(" / "):"")+'</td></tr>').join("")+'</table>'
    :'<div class="empty">no channels in this window</div>';
  drawMap();
}
async function load(){
  try{const d=await getJSON("/api/overview?hours="+HOURS);render(d);
    status(true,"updated "+new Date().toLocaleTimeString()+(d.rollup?" · rollup "+ago(d.rollup):""));}
  catch(e){status(false,e.message);emptyMsg(document.getElementById("perhour"),e.message);}
}
load();setInterval(load,30000);
let rt=null;window.addEventListener("resize",()=>{clearTimeout(rt);rt=setTimeout(()=>{if(DATA)render(DATA);},200);});
""")

# ---------------------------------------------------------------- propagation
PROPAGATION = ui.page("Propagation", "/propagation", r"""
<div class="controls" style="margin-bottom:14px"><span class="dimtxt" style="font-size:12px">last</span>
  <span class="controls" id="days"></span><span class="dimtxt" style="font-size:12px;margin-left:12px">band</span>
  <span class="controls" id="band"></span></div>
<div class="panel"><h2>When each ground station is heard here <span class="hint">UTC hour of day</span></h2>
  <div class="note" id="mxnote"></div><div id="matrix"></div></div>
<div class="panel"><h2>Auto-band learned scores <span class="hint">PDUs/min EWMA by band and UTC hour (from band-history.json)</span></h2>
  <div id="bhmatrix"></div></div>
<div class="panel"><h2>From the aircraft <span class="hint" id="avhint">what aircraft report hearing, from where they are</span></h2>
  <div class="note">An aircraft logging on lists the ground-station frequencies it is listening to and those it hears.
    Each dot is one such report at the aircraft's position: green heard, grey listened but not heard. Pick a frequency.</div>
  <div class="controls" id="avsel" style="margin-bottom:8px"></div><div id="avmap"></div><div class="note" id="avnote"></div></div>
""", r"""
let DAYS=+q("days",7),BAND=q("band","all"),DATA=null,AV=q("av","");
btnGroup("days",[1,3,7,30,90],DAYS,v=>v+"d",v=>{DAYS=+v;setQ({days:v});load();});
function cellColor(h,l,known){
  if(!known){if(!h)return "var(--panel2)";const a=Math.min(1,.25+h*.15);return "rgba(63,185,80,"+a+")";}
  if(!l&&!h)return "var(--panel2)";if(!l)return "rgba(63,185,80,.5)";
  const f=Math.min(1,h/l);return f===0?"#5a2a2e":"rgba(63,185,80,"+(0.15+0.85*f).toFixed(2)+")";}
function drawMatrix(d){
  const host=document.getElementById("matrix");
  if(!d.rows.length){emptyMsg(host,"nothing heard or listened to in this window");return;}
  document.getElementById("mxnote").innerHTML=d.listen_known
    ?"Each cell is the share of the hours the receiver listened to that frequency (2 minutes or more) (at that UTC hour, over the window) in which it heard the station: bright green always, dark red listened but never heard, blank not listened. Dimmed rows are frequencies no squitter listed as on the air, so not hearing them says little. Rows with no listening data are counts of hours heard."
    :"No listening data yet (the archive has no hfdl-receiver lines, e.g. only dumphfdl captures): cells show hours heard, and blank cannot be told from not listening.";
  const nowH=new Date(d.now*1000).getUTCHours();
  let h='<table><tr><th>station</th><th>kHz</th><th>km</th>';
  for(let i=0;i<24;i++)h+='<th style="padding:4px 0;text-align:center;width:24px'+(i===nowH?';color:var(--fg)':'')+'">'+String(i).padStart(2,"0")+'</th>';
  h+='<th>hours heard</th><th>PDUs</th><th>best SNR</th></tr>';
  let lastBand=null;
  d.rows.forEach(r=>{if(r.band!==lastBand){lastBand=r.band;h+='<tr><td colspan="30" class="l" style="color:'+(BAND_COLORS[r.band]||"")+';padding-top:10px"><b>'+r.band+' MHz</b></td></tr>';}
    h+='<tr'+(r.on_air?'':' style="opacity:.45" title="no squitter in the window listed this frequency as on the air"')+'><td>'+
      esc(r.name||r.gs)+(r.on_air?'':' <span class="dimtxt">(off air?)</span>')+'</td><td class="mono">'+r.freq+'</td><td>'+(r.km!=null?fmt(r.km):"")+'</td>';
    for(let i=0;i<24;i++){const known=r.listened.some(x=>x>0);
      h+='<td style="padding:1px"><div title="'+String(i).padStart(2,"0")+'Z: heard '+r.heard[i]+' of '+r.listened[i]+' hours listened" style="height:16px;border-radius:2px;background:'+
        cellColor(r.heard[i],r.listened[i],known)+'"></div></td>';}
    h+='<td>'+r.hours_heard+'</td><td>'+fmt(r.n)+'</td><td>'+(r.best_snr==null?"":r.best_snr.toFixed(1))+'</td></tr>';});
  host.innerHTML=h+'</table>';
}
function drawAV(){
  if(!DATA)return;const d=DATA,keys=Object.keys(d.aircraft_view);
  const sel=document.getElementById("avsel"),host=document.getElementById("avmap");
  if(!keys.length){sel.innerHTML="";emptyMsg(host,"no aircraft frequency reports in this window");return;}
  const name=id=>{const s=d.stations.find(x=>x.id==id);return s?s.short:"GS "+id;};
  keys.sort((a,b)=>d.aircraft_view[b].length-d.aircraft_view[a].length);
  if(!keys.includes(AV))AV=keys[0];
  sel.innerHTML='<select id="avs">'+keys.map(k=>{const [g,f]=k.split("/");const n=d.aircraft_view[k],hh=n.filter(x=>x[2]).length;
    return '<option value="'+k+'"'+(k===AV?" selected":"")+'>'+esc(name(g))+' '+f+' kHz: '+hh+' of '+n.length+' heard</option>';}).join("")+'</select>';
  document.getElementById("avs").onchange=e=>{AV=e.target.value;setQ({av:AV});drawAV();};
  const [g,f]=AV.split("/"),gs=d.stations.find(x=>x.id==g),pts=d.aircraft_view[AV];
  const fr=frame(pts.map(p=>[p[0],p[1]]).concat(gs?[[gs.lat,gs.lon]]:[]),60);
  const m=worldMap(host,fr,{maxH:480});
  drawGrayline(m,d.now);
  pts.slice().sort((a,b)=>a[2]-b[2]).forEach(p=>{const [x,y]=m.P(p[0],p[1]);
    m.s.appendChild(el("circle",{cx:x,cy:y,r:3,fill:p[2]?"#3fb950":"#8b98a5","fill-opacity":p[2]?.9:.45}));});
  if(gs){const [x,y]=m.P(gs.lat,gs.lon);m.s.appendChild(el("rect",{x:x-6,y:y-6,width:12,height:12,rx:2,fill:"#4aa8ff"}));
    m.s.appendChild(el("text",{x:x+9,y:y+4,class:"maplbl"},gs.short+" "+f));}
  const hh=pts.filter(p=>p[2]).length;
  document.getElementById("avnote").textContent=pts.length+" reports, "+hh+" heard ("+Math.round(100*hh/pts.length)+"%)";
}
function drawBandHistory(d){
  const host=document.getElementById("bhmatrix"),bh=d.band_history;
  if(!bh){emptyMsg(host,"no band-history.json yet (start hfdl-receiver with --band auto)");return;}
  const bands=Object.keys(bh).filter(k=>k!=="tried").map(Number).sort((a,b)=>b-a);
  if(!bands.length){emptyMsg(host,"no band dwells recorded yet");return;}
  const nowH=new Date(d.now*1000).getUTCHours(),tried=bh.tried||{};
  let maxV=0.5;
  bands.forEach(b=>Object.values(bh[b]||{}).forEach(v=>{if(v>maxV)maxV=v;}));
  let h='<table><tr><th>band</th>';
  for(let i=0;i<24;i++)h+='<th style="padding:4px 0;text-align:center;width:24px'+(i===nowH?';color:var(--fg)':'')+'">'+String(i).padStart(2,"0")+'</th>';
  h+='<th>last dwelt</th></tr>';
  bands.forEach(b=>{
    h+='<tr><td style="color:'+(BAND_COLORS[b]||"")+'"><b>'+b+' MHz</b></td>';
    for(let i=0;i<24;i++){
      const v=(bh[b]||{})[String(i)];
      const bg=v==null?"var(--panel2)":v===0?"#5a2a2e":"rgba(74,168,255,"+(0.18+0.82*Math.min(1,v/maxV)).toFixed(2)+")";
      const tip=String(i).padStart(2,"0")+"Z: "+(v==null?"unscored":v.toFixed(2)+" PDUs/min");
      h+='<td style="padding:1px"><div title="'+tip+'" style="height:16px;border-radius:2px;background:'+bg+'"></div></td>';
    }
    h+='<td>'+(tried[b]?ago(tried[b]):"–")+'</td></tr>';
  });
  host.innerHTML=h+'</table>';
}
onMap(drawAV);
async function load(){
  try{const d=await getJSON("/api/propagation?days="+DAYS+"&band="+BAND);DATA=d;
    btnGroup("band",["all"].concat(d.bands),BAND,v=>v==="all"?"all":v+" MHz",v=>{BAND=v;setQ({band:v==="all"?null:v});load();});
    drawMatrix(d);drawBandHistory(d);drawAV();status(true,"updated "+new Date().toLocaleTimeString());}
  catch(e){status(false,e.message);emptyMsg(document.getElementById("matrix"),e.message);}
}
load();setInterval(load,120000);
let rt=null;window.addEventListener("resize",()=>{clearTimeout(rt);rt=setTimeout(drawAV,200);});
""")

# ---------------------------------------------------------------- network
NETWORK = ui.page("Network", "/network", r"""
<div class="controls" style="margin-bottom:14px"><span class="dimtxt" style="font-size:12px">timeline</span>
  <span class="controls" id="hrs"></span></div>
<div class="panel"><h2>The HFDL network, from squitters <span class="hint" id="nethint"></span></h2>
  <div class="note">Every ground station's squitter lists the frequencies in use at itself and at several others,
    so one receiver sees the whole network's state. Assigned frequencies come from the system table; the ones on
    the air are the newest squitter listing that station.</div>
  <div id="net"></div></div>
<div class="panel"><h2>Frequencies on the air over time <span class="hint">a mark for each hour a squitter listed it</span></h2>
  <div id="tl"></div></div>
""", r"""
let HOURS=+q("hours",48),DATA=null;
btnGroup("hrs",[24,48,168,336],HOURS,v=>v<48?v+"h":(v/24)+"d",v=>{HOURS=+v;setQ({hours:v});load();});
function render(d){
  DATA=d;const name=id=>{const s=d.stations.find(x=>x.id==id);return s?s.short:"GS "+id;};
  const listed=d.stations.filter(s=>s.now).length;
  document.getElementById("nethint").textContent="system table v"+d.systable_version+" · "+listed+" of "+d.stations.length+" stations listed";
  document.getElementById("net").innerHTML='<table><tr><th>station</th><th>id</th><th class="l">assigned (on the air)</th><th>as of</th><th class="l">reported by</th></tr>'+
    d.stations.map(s=>{const on=new Set(s.now?s.now.freqs:[]);const stale=s.now&&(d.now-s.now.last)>6*3600;
      return '<tr><td>'+esc(s.name)+'</td><td>'+s.id+'</td><td class="l">'+s.freqs.map(f=>'<span class="chip'+(on.has(f)?(stale?" stale":" on"):"")+'"'+(on.has(f)&&stale?' title="on the air when last listed, more than 6 hours ago"':'')+'>'+f+'</span>').join("")+
        '</td><td>'+(s.now?ago(s.now.last):"never listed")+'</td><td class="l">'+(s.now?esc(name(s.now.via)):"")+'</td></tr>';}).join("")+'</table>';
  // timeline
  const host=document.getElementById("tl"),rows=[];
  d.stations.forEach(s=>Object.keys(s.timeline).sort((a,b)=>b-a).forEach(f=>rows.push({s,f,h:new Set(s.timeline[f])})));
  if(!rows.length){emptyMsg(host,"no squitters in this window");return;}
  const W=Math.max(400,host.clientWidth||900),padL=170,rh=14,H=rows.length*rh+26,t0=d.t0,n=Math.ceil((d.now-t0)/3600);
  host.innerHTML="";const svg=el("svg",{viewBox:"0 0 "+W+" "+H,width:W,height:H});host.appendChild(svg);
  const cw=(W-padL-8)/n;
  for(let i=0;i<=n;i++){const h=t0+i*3600;if(new Date(h*1000).getUTCHours()%(n>100?24:6)===0){
    svg.appendChild(el("line",{x1:padL+i*cw,y1:0,x2:padL+i*cw,y2:H-18,class:"gl"}));
    svg.appendChild(el("text",{x:padL+i*cw,y:H-5,"text-anchor":"middle",class:"ax"},n>100?dayLabel(h):hourLabel(h)));}}
  let prev=null;
  rows.forEach((r,j)=>{const y=j*rh;
    svg.appendChild(el("text",{x:padL-6,y:y+10,"text-anchor":"end",class:"ax"},(r.s!==prev?r.s.short+"  ":"")+r.f));prev=r.s;
    const c=BAND_COLORS[d.band_of[r.f]]||"#4aa8ff";
    for(let i=0;i<n;i++)if(r.h.has(t0+i*3600))svg.appendChild(el("rect",{x:padL+i*cw,y:y+2,width:Math.max(1,cw-.5),height:rh-4,fill:c}));});
}
async function load(){
  try{const d=await getJSON("/api/network?hours="+HOURS);render(d);status(true,"updated "+new Date().toLocaleTimeString());}
  catch(e){status(false,e.message);emptyMsg(document.getElementById("net"),e.message);}
}
load();setInterval(load,60000);
let rt=null;window.addEventListener("resize",()=>{clearTimeout(rt);rt=setTimeout(()=>{if(DATA)render(DATA);},200);});
""")

# ---------------------------------------------------------------- flights
FLIGHTS = ui.page("Flights", "/flights", r"""
<div class="controls" style="margin-bottom:14px"><span class="dimtxt" style="font-size:12px">last</span>
  <span class="controls" id="hrs"></span></div>
<div class="panel"><h2>Aircraft positions <span class="hint" id="fhint"></span></h2>
  <div class="note">Positions are what aircraft report: HFDL performance data and logons (to the second, the aircraft's own),
    ADS-C, and ACARS position reports. A line joins each to the ground station it was working. Click an aircraft.</div>
  <div id="fmap"></div><div class="note" id="fnote"></div></div>
<div class="panel"><h2>Aircraft <span class="hint">newest first</span></h2><div id="flist"></div></div>
""", r"""
let HOURS=+q("hours",6),DATA=null,SEL=q("ac","");
btnGroup("hrs",[1,2,6,24,72],HOURS,v=>v+"h",v=>{HOURS=+v;setQ({hours:v});load();});
function select(k){SEL=SEL===k?"":k;setQ({ac:SEL||null});render(DATA);}
function drawMap(){
  if(!DATA)return;const d=DATA,host=document.getElementById("fmap");
  const st=d.stations.filter(s=>s.lat!=null),byId={};st.forEach(s=>byId[s.id]=s);
  const withT=d.aircraft.filter(a=>a.track.length),sel=withT.find(a=>a.key===SEL);
  let pts=(sel?[sel]:withT).flatMap(a=>a.track.map(p=>[p[1],p[2]]));
  const used=new Set((sel?[sel]:withT).flatMap(a=>a.track.map(p=>p[4])));
  pts=pts.concat(st.filter(s=>used.has(s.id)).map(s=>[s.lat,s.lon]));
  if(!pts.length)pts=st.map(s=>[s.lat,s.lon]);
  const m=worldMap(host,frame(pts,sel?20:60),{maxH:560});
  st.forEach(s=>{const [x,y]=m.P(s.lat,s.lon),u=used.has(s.id);if(x<0||x>m.W||y<0||y>m.H)return;
    m.s.appendChild(el("rect",{x:x-5,y:y-5,width:10,height:10,rx:2,fill:u?"#4aa8ff":"#5a6878"}));
    m.s.appendChild(el("text",{x:x+8,y:y+4,class:"maplbl","fill-opacity":u?1:.5},s.short));});
  withT.forEach(a=>{const on=a.key===SEL,dim=SEL&&!on,last=a.track[a.track.length-1],g=byId[last[4]];
    if(g&&(on||!SEL))m.s.appendChild(el("path",{d:gcPath(m,[last[1],last[2]],[g.lat,g.lon],24),fill:"none",
      stroke:"#4aa8ff","stroke-opacity":on?.7:.2,"stroke-width":1}));
    if(a.track.length>1){let d2="",prev=null;a.track.forEach((p,i)=>{let lo=m.U(p[2]);
        if(prev!=null){while(lo-prev>180)lo-=360;while(lo-prev<-180)lo+=360;}prev=lo;
        d2+=(i?"L":"M")+m.X(lo).toFixed(1)+" "+m.Y(p[1]).toFixed(1);});
      m.s.appendChild(el("path",{d:d2,fill:"none",stroke:on?"#e3b341":"#e6edf3","stroke-opacity":dim?.12:on?.9:.4,"stroke-width":on?2:1}));}
    const [x,y]=m.P(last[1],last[2]);
    const c=el("circle",{cx:x,cy:y,r:on?5:3,fill:on?"#e3b341":"#e6edf3","fill-opacity":dim?.2:.9,style:"cursor:pointer"});
    c.appendChild(el("title",null,(a.flight||"")+" "+(a.reg||"")+" "+(a.icao||"")+" at "+ll(last[1],last[2])+", "+ago(last[0])));
    c.addEventListener("click",()=>select(a.key));m.s.appendChild(c);
    if(on||(!SEL&&withT.length<40))m.s.appendChild(el("text",{x:x+6,y:y-5,class:"maplbl","fill-opacity":dim?.2:.85},a.flight||a.reg||a.icao||""));});
  document.getElementById("fnote").textContent=sel?(sel.flight||sel.key)+": "+sel.track.length+" positions":withT.length+" aircraft with positions, "+d.aircraft.length+" heard";
}
onMap(drawMap);
function render(d){
  DATA=d;document.getElementById("fhint").textContent=d.aircraft.length+" aircraft in "+d.hours+"h";
  const name=id=>{const s=d.stations.find(x=>x.id==id);return s?s.short:(id==null?"":"GS "+id);};
  document.getElementById("flist").innerHTML=d.aircraft.length?'<table><tr><th>flight</th><th class="l">reg</th><th class="l">ICAO</th><th>last heard</th><th class="l">via</th><th>kHz</th>'+
    '<th>PDUs</th><th>messages</th><th>positions</th><th>best SNR</th><th class="l">last position</th><th class="l">recent events</th></tr>'+
    d.aircraft.map(a=>{const last=a.track[a.track.length-1];
      return '<tr class="click'+(a.key===SEL?' on':'')+'" data-k="'+esc(a.key)+'"><td class="mono">'+esc(a.flight||"")+'</td><td class="l mono">'+esc(a.reg||"")+
      '</td><td class="l mono">'+esc(a.icao||"")+'</td><td>'+ago(a.last)+'</td><td class="l">'+esc(name(a.gs))+'</td><td>'+(a.freq||"")+
      '</td><td>'+a.pdus+'</td><td>'+(a.msgs_window?'<a href="/messages?key='+encodeURIComponent(a.key)+'">'+a.msgs_window+'</a>':"")+
      '</td><td>'+(a.track.length||"")+'</td><td>'+(a.best_snr==null?"":a.best_snr.toFixed(1))+'</td><td class="l">'+(last?ll(last[1],last[2])+" "+ago(last[0]):"")+
      '</td><td class="l" style="font-size:11.5px">'+a.events.slice(-3).map(e=>esc(e[1].replace(" request","").replace(" (DLS)",""))+" "+hhmm(e[0])).join(", ")+'</td></tr>';}).join("")+'</table>'
    :'<div class="empty">no aircraft in this window</div>';
  document.querySelectorAll("#flist tr[data-k]").forEach(tr=>tr.onclick=e=>{if(e.target.tagName!=="A")select(tr.dataset.k);});
  drawMap();
}
async function load(){
  try{const d=await getJSON("/api/flights?hours="+HOURS);render(d);status(true,"updated "+new Date().toLocaleTimeString());}
  catch(e){status(false,e.message);emptyMsg(document.getElementById("fmap"),e.message);}
}
load();setInterval(load,60000);
let rt=null;window.addEventListener("resize",()=>{clearTimeout(rt);rt=setTimeout(drawMap,200);});
""")

# ---------------------------------------------------------------- messages
MESSAGES = ui.page("Messages", "/messages", r"""
<div class="panel"><h2>ACARS over HFDL <span class="hint" id="mhint"></span></h2>
  <form class="controls" id="f" style="margin-bottom:10px">
    <input name="ac" placeholder="aircraft: reg, flight, ICAO" size="20">
    <input name="text" placeholder="text contains" size="18">
    <input name="label" placeholder="label" size="5">
    <select name="dir"><option value="">both ways</option><option value="DL">air → ground</option><option value="UL">ground → air</option></select>
    <select name="gs" id="gssel"><option value="">any station</option></select>
    <select name="hours"><option value="0">all time</option><option value="1">1h</option><option value="6">6h</option><option value="24">24h</option><option value="168">7d</option><option value="720">30d</option></select>
    <label class="dimtxt" style="font-size:12px"><input type="checkbox" name="all" value="1"> include empty</label>
    <button type="submit" class="on">search</button><a id="csv" style="font-size:12px;margin-left:6px">CSV</a>
  </form>
  <div class="note" id="labels"></div>
  <div id="msgs"></div><div class="controls" id="pager" style="margin:8px 0"></div></div>
""", r"""
const F=document.getElementById("f");let OFF=0;
["ac","text","label","dir","gs","hours","key"].forEach(k=>{const v=q(k,"");if(v&&F.elements[k])F.elements[k].value=v;});
if(q("all","")==="1")F.elements.all.checked=true;
function params(){const p=new URLSearchParams();
  for(const k of ["ac","text","label","dir","gs","hours"]){const v=F.elements[k].value.trim();if(v&&v!=="0")p.set(k,v);}
  if(q("key",""))p.set("key",q("key",""));
  p.set("hide_empty",F.elements.all.checked?"0":"1");if(F.elements.all.checked)p.set("all","1");return p;}
F.onsubmit=e=>{e.preventDefault();OFF=0;history.replaceState(null,"","/messages?"+params());load();};
function appText(a){if(!a)return "";
  if(a.current_link){const l=a.current_link;return "media advisory: "+(l.established?"now on ":"lost ")+l.descr+
    (a.links_avail&&a.links_avail.length?"; available: "+a.links_avail.map(x=>x.descr).join(", "):"");}try{const s=JSON.stringify(a);return s.length>400?s.slice(0,400)+"…":s;}catch(e){return "";}}
async function load(){
  const p=params();p.set("offset",OFF);p.set("limit",200);
  document.getElementById("csv").href="/api/messages.csv?"+p;
  try{const d=await getJSON("/api/messages?"+p);
    const gs=document.getElementById("gssel");if(gs.options.length<2){d.stations.forEach(s=>gs.add(new Option(s.name,s.id)));gs.value=q("gs","");}
    document.getElementById("mhint").textContent=fmt(d.total)+" messages"+(q("key","")?" for "+q("key",""):"");
    document.getElementById("labels").innerHTML=d.labels.length?"labels: "+d.labels.map(l=>'<a href="#" class="chip" data-l="'+esc(l[0])+'">'+esc(l[0])+" "+l[1]+'</a>').join(""):"";
    document.querySelectorAll("#labels a").forEach(a=>a.onclick=e=>{e.preventDefault();F.elements.label.value=a.dataset.l;F.onsubmit(e);});
    const tx=document.getElementById("text").value;
    const mark=s=>{s=esc(s);if(!tx)return s;const i=s.toLowerCase().indexOf(esc(tx).toLowerCase());
      return i<0?s:s.slice(0,i)+'<mark>'+s.slice(i,i+esc(tx).length)+'</mark>'+s.slice(i+esc(tx).length);};
    document.getElementById("msgs").innerHTML=d.messages.length?'<table><tr><th>time (UTC)</th><th>kHz</th><th class="l">station</th><th></th>'+
      '<th class="l">flight</th><th class="l">reg</th><th>label</th><th>SNR</th><th class="l">text</th></tr>'+
      d.messages.map(m=>'<tr><td class="mono">'+ymdhm(m.t).slice(5)+'</td><td>'+m.freq+'</td><td class="l">'+esc(m.gs_name||"")+'</td><td>'+(m.dir==="UL"?"↑":"↓")+
        '</td><td class="l mono"><a href="/flights?hours=72&ac='+encodeURIComponent(m.key||"")+'">'+esc(m.flight||"")+'</a></td><td class="l mono">'+esc(m.reg||"")+
        '</td><td class="mono">'+esc(m.label||"")+'</td><td>'+(m.snr==null?"":m.snr.toFixed(0))+'</td><td class="wrap mono" style="font-size:11.5px;max-width:700px">'+
        mark(m.text||"").replace(/\n/g,"<br>")+(m.app?'<div class="dimtxt">'+esc(appText(m.app))+'</div>':"")+'</td></tr>').join("")+'</table>'
      :'<div class="empty">no messages match</div>';
    const pg=document.getElementById("pager");pg.innerHTML="";
    if(d.total>d.limit){pg.innerHTML=(OFF>0?'<button id="prev">newer</button>':"")+'<span class="dimtxt" style="font-size:12px">'+(OFF+1)+'–'+Math.min(d.total,OFF+d.limit)+' of '+d.total+'</span>'+
      (OFF+d.limit<d.total?'<button id="next">older</button>':"");
      if(document.getElementById("prev"))document.getElementById("prev").onclick=()=>{OFF=Math.max(0,OFF-d.limit);load();};
      if(document.getElementById("next"))document.getElementById("next").onclick=()=>{OFF+=d.limit;load();};}
    status(true,"updated "+new Date().toLocaleTimeString());
  }catch(e){status(false,e.message);emptyMsg(document.getElementById("msgs"),e.message);}
}
F.elements.text.id="text";
load();
""")
