'use strict';
(() => {
  const el = k => document.getElementById('hs-'+k);
  if (!el('panel') || token==='offline') return;
  const sources={demo:'합성 예제',csv:'CSV',kiwoom_mock:'키움 모의'};
  const intervals={'1m':'1분봉','5m':'5분봉','1d':'일봉'};
  const qty=n=>n.toLocaleString('ko-KR');
  const symbols=k=>el(k).value.trim().split(/[\s,]+/);
  const name=d=>[sources[d.source],intervals[d.interval],d.start+' ~ '+d.end,qty(d.count)+'행',d.id.slice(0,8)].join(' · ');
  const item=()=>state?.datasets.find(d=>d.id===el('dataset').value);
  const opts=()=>({cache:'no-store',redirect:'error',signal:AbortSignal.timeout(90000),headers:{'X-Argos-Session':token}});
  const today=Date.now()+9*3600000, day=n=>new Date(today-n*86400000).toISOString().slice(0,10);
  el('from').value=day(6);el('to').value=el('from').max=el('to').max=day(0);
  let state,waiting=false,timer,lastRevision=-1,inspected='';
  const criteria=()=>({dataset_id:el('dataset').value,symbols:symbols('symbols'),start:el('start').value,end:el('end').value});
  function controls(){
    const locked=waiting || !state || state.busy || finished, d=item();
    el('fields').disabled=locked;
    el('refresh').disabled=waiting || finished;
    el('download').disabled=locked || !d;
    el('dataset').disabled=locked || !d;
    el('selection').disabled=locked || !d || d.interval!=='1m' || d.basis!=='raw';
    el('cancel').hidden=!state?.busy || state.active==='saving';
    el('cancel').disabled=waiting || finished;
    el('import').disabled=!el('file').files.length;
    el('replace').disabled=!el('parent').value;
    el('collect').disabled=!el('consent').checked || !el('pages').checkValidity();
    const q=criteria(), chosen=state?.selection;
    const valid=inspected===JSON.stringify(q) && state?.quality && (!chosen ||
      (q.dataset_id===chosen.id && q.start===chosen.start && q.end===chosen.end &&
       q.symbols.sort().join()===chosen.symbols.join()));
    el('quality').hidden=!valid;
    el('attach').disabled=locked || !valid || !state.selection || !state.quality.token;
  }
  function source(){
    const mode=el('source').value, csv=mode==='csv';
    el('local').hidden=!csv;el('remote').hidden=mode!=='kiwoom';
    el('example').hidden=mode!=='demo';el('rights').hidden=el('base').hidden=mode==='demo';
    el('consent').checked=el('replace').checked=false;
    const parent=el('parent'), current=parent.value;
    parent.replaceChildren(new Option('새 자료로 저장',''));
    for(const d of state?.datasets||[]){
      if(csv ? d.source==='csv' && d.basis===el('basis').value :
          d.source==='kiwoom_mock' && d.interval===el('interval').value)
        parent.add(new Option('이어 받기 · '+name(d),d.id,false,d.id===current));
    }
    controls();
  }
  function select(){
    const d=item(), c=d?.coverage;
    el('info').classList.toggle('partial',c?.complete===false);
    el('info').textContent=d?[
      sources[d.source]+' · '+(d.basis==='raw'?'원주가':'수정주가')+' · '+intervals[d.interval]+' · '+qty(d.days)+'일 · '+qty(d.symbols.length)+'종목 · '+qty(d.count)+'행',
      '구간 내부 빈 봉 '+qty(d.gaps)+'개 · 종목별 빠진 날짜 합계 '+qty(d.missing_symbol_days)+'일 · 자료 지문 '+d.digest.slice(0,16),
      '종목 '+d.symbols.join(', '),
      c?('이 버전을 만든 조회 · '+(c.complete?'완료':'부분 수집')+' · '+c.start+' ~ '+c.end+' · '+c.pages+
          '페이지 · 평일 예상 대비 빈 봉 '+qty(c.missing)+'개 · 요청 종목 '+c.symbols.join(', ')):'',
      d.parent?'이전 버전 '+d.parent.slice(0,8)+' · 추가 '+qty(d.added)+'행 · 정정 '+qty(d.changed)+'행':'',
      d.interval!=='1m'||d.basis!=='raw'?'보관 및 내보내기 전용입니다.':''
    ].filter(Boolean).join('\n'):'아직 보관된 자료가 없습니다.';
    el('symbols').value=d?.symbols.slice(0,6).join(', ')||'';
    for (const k of ['start','end']) {
      el(k).min=d?.start||'';el(k).max=d?.end||'';el(k).value=d?.[k]||'';
    }
    controls();
  }
  function draw(s) {
    if(s.order_enabled!==false || !Number.isInteger(s.revision) || !Array.isArray(s.datasets))throw Error();
    state=s;
    el('progress').hidden=!s.busy;el('progress').value=s.progress;
    el('status').textContent=s.busy?'처리 중 '+s.progress+'%':'보관 '+s.datasets.length+'개 · 주문 잠금';
    el('message').textContent=s.message;
    el('error').textContent=s.error;
    if(s.busy || s.revision===lastRevision)return;
    lastRevision=s.revision;
    const list=el('dataset'),current=list.value, d=s.last?.summary, c=s.last?.collection;
    list.replaceChildren(...s.datasets.map(r=>new Option(name(r),r.id)));
    if(d)list.value=d.id;
    else if(s.datasets.some(r=>r.id===current))list.value=current;
    if(!current || d || list.value!==current)select();
    source();
    if(d)el('message').textContent+=' · 추가 '+qty(d.added)+' · 정정 '+qty(d.changed)+' · 중복 '+qty(d.duplicates);
    if(c?.pages!==undefined){
      el('coverage').hidden=false;
      el('coverage').classList.toggle('partial',!c.complete);
      el('coverage').textContent=[(c.complete?'조회 완료':'부분 수집')+' · '+c.pages+'페이지 · '+c.reason,
        ...c.boundaries.map(b=>b.symbol+' · '+(b.rows?b.first+' ~ '+b.last:'수신 없음')+' · '+qty(b.rows)+'행 · 평일 예상 대비 빈 봉 '+qty(b.missing_slots)),
        '정규장 밖 '+qty(c.outside_session)+' · 범위 밖 '+qty(c.outside_dates)+' · 미완성 '+qty(c.unfinished)+' · 중복 '+qty(c.duplicates)].join('\n');
    }else if(d)el('coverage').hidden=true;
    const q=s.quality;
    if(q){
      el('quality').textContent=['공통 거래일 '+q.usable_days+'일 · 거래량 0인 봉 '+qty(q.zero_volume_minutes)+'개',
        '전부 빠진 평일 '+q.missing_dates.length+'일 (휴장 미확인) · 일부 누락 '+q.incomplete_dates.length+'일 · 누락 봉 '+qty(q.missing_minutes+q.absent_minutes)+'개',
        q.missing_dates.length?'자료 없는 평일 예시 · '+q.missing_dates.slice(0,10).join(', '):'',
        ...q.missing.map(r=>r.date+' · '+r.symbol+' · '+r.minutes.length+'개 누락 ('+r.minutes.slice(0,4).join(', ')+')'),
        q.reason || (q.token?'판단 1분 뒤 시작하는 봉의 시가로 최대 1주 체결을 가정합니다. 거래량이 없으면 체결하지 않습니다.':'최소 4일이 필요합니다.')
      ].filter(Boolean).join('\n');
    }
  }
  async function request(action,data={}){
    if(waiting || finished || (action && !state))return;
    clearTimeout(timer);waiting=true;controls();
    try{
      const opt=opts();
      if(action){
        if(action==='csv'){
          const file=el('file').files[0];
          if(!file || file.size>64*1024*1024)throw Error('파일은 64 MiB 이하여야 합니다.');
          data.csv=new TextDecoder('utf-8',{fatal:true}).decode(await file.arrayBuffer());
        }
        if(action==='prepare')inspected=JSON.stringify(data);
        else if(action!=='cancel')inspected='';
        opt.method='POST';opt.headers['Content-Type']='application/json';
        opt.body=JSON.stringify({action,revision:state.revision,...data});
      }
      const res=await fetch('/history',opt),s=await res.json();
      if(!res.ok)throw Error(s.error||'상태를 새로고침한 뒤 확인하세요.');
      draw(s);
    }catch(err){
      if(action==='prepare')inspected='';
      el('error').textContent=/[가-힣]/.test(err.message)?err.message:'연결과 파일 형식을 확인하고 새로고침하세요. 요청을 다시 보내지 않았습니다.';
    }finally{
      waiting=false;controls();
      if(state?.busy)timer=setTimeout(()=>request(),550);
    }
  }
  el('panel').addEventListener('toggle',()=>{if(el('panel').open)request();});
  el('refresh').onclick=()=>request();
  el('demo').onclick=()=>request('demo');
  el('cancel').onclick=()=>request('cancel');
  el('prepare').onclick=()=>request('prepare',criteria());
  el('dataset').onchange=()=>{el('coverage').hidden=true;select();};
  el('selection').oninput=controls;
  el('file').onchange=el('consent').onchange=controls;
  el('source').onchange=el('basis').onchange=el('interval').onchange=source;
  el('parent').onchange=()=>{el('replace').checked=el('consent').checked=false;controls();};
  el('remote').oninput=e=>{if(e.target!==el('consent'))el('consent').checked=false;controls();};
  el('import').onclick=()=>request('csv',{basis:el('basis').value,parent:el('parent').value||null,replace:el('replace').checked});
  el('collect').onclick=()=>{
    if(!el('consent').checked)return;
    el('consent').checked=false;
    request('kiwoom',{confirmed:true,symbols:symbols('codes'),start:el('from').value,end:el('to').value,
      max_pages:el('pages').valueAsNumber,interval:el('interval').value,parent:el('parent').value||null});
  };
  el('attach').onclick=()=>{
    if(el('attach').disabled)return;
    window.dispatchEvent(new CustomEvent('argos-history',{detail:{market:state.selection,token:state.quality.token}}));
  };
  el('download').onclick=async()=>{
    const d=item();if(!d || waiting || finished)return;
    waiting=true;controls();
    try{
      const res=await fetch('/history/export?run_id='+d.id,opts());
      if(!res.ok || !res.headers.get('Content-Type')?.startsWith('text/csv'))throw Error();
      const link=document.createElement('a');
      link.download='argos-history-'+d.id+'.csv';link.href=URL.createObjectURL(await res.blob());
      link.click();setTimeout(()=>URL.revokeObjectURL(link.href),5000);
    }catch{el('error').textContent='보관 버전과 파일 저장을 확인하세요.';}
    finally{waiting=false;controls();}
  };
})();
