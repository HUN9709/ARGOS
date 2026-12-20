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
  let state,waiting=false,timer,lastRevision=-1,inspected='',inspectionRevision=-1,reading=false;
  const isRegular=()=>el('mode').value==='regular';
  const isBulk=()=>el('source').value==='bulk';
  const liquidity=()=>({participation_bps:el('participation').valueAsNumber,
    max_slice:el('slice').valueAsNumber,range_bps:el('range').valueAsNumber});
  function criteria(){
    const q={dataset_id:el('dataset').value,symbols:symbols('symbols'),start:el('start').value,end:el('end').value};
    if(isRegular())q.regular={interval_minutes:Number(el('decision').value),
      calendar_csv:el('calendar-text').value,liquidity:liquidity()};
    return q;
  }
  function controls(){
    const locked=waiting || reading || !state || state.busy || finished, d=item();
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
    el('morning').hidden=isRegular();
    el('regular').hidden=!isRegular();
    const invalid=isRegular() && ['participation','slice','range'].some(k=>!el(k).checkValidity());
    el('prepare').disabled=invalid;
    if(isRegular()){
      const cfg=liquidity();
      el('assumptions').textContent=invalid?'참여율은 1~10,000bp, 분당 한도는 1~10주, 반영률은 0~10,000bp의 정수로 입력하세요.':
        '판단 뒤 1분봉 거래량의 '+cfg.participation_bps/100+'%를 내림해 분당 최대 '+cfg.max_slice+
        '주까지 종가에 체결한다고 가정합니다. 1주 미만이면 미체결입니다. 분봉 고저 차이의 '+cfg.range_bps/100+'%를 비용에 더합니다.';
    }
    const q=criteria(), chosen=state?.selection;
    const valid=state?.revision===inspectionRevision && inspected===JSON.stringify(q) && state.quality && (!chosen ||
      (q.dataset_id===chosen.id && q.start===chosen.start && q.end===chosen.end &&
       q.symbols.sort().join()===chosen.symbols.join()));
    el('quality').hidden=!valid;
    el('attach').disabled=locked || invalid || !valid || !state.selection || !state.quality.token || state.quality.blocked;
  }
  function jobSummary(job){
    return [
      (job.status==='paused'?'중단':'조회 종료')+' · '+job.id.slice(0,8)+' · '+job.start+' ~ '+job.end+
        ' · '+intervals[job.interval]+' · '+job.symbols.join(', '),
      '누적 '+qty(job.pages)+'페이지 · 저장 대상 '+qty(job.rows)+'행 · 중복 '+qty(job.duplicates)+
        '행 · 제외 '+qty(job.skipped)+'행 · 평일 예상 대비 빈 봉 '+qty(job.missing)+'개',
      job.closing_marks?'15:30 종가 '+qty(job.closing_marks)+'행 별도 보관 · 정규장 검사에서 장 마감 형태를 확인하세요.':'',
      job.symbol?'다음 구간 '+job.symbol+' · '+job.since+' ~ '+job.through:'',
      job.dataset_id?'저장 버전 '+job.dataset_id.slice(0,8):'',
      job.reason
    ].filter(Boolean).join('\n');
  }
  function jobs(){
    const list=el('job'),selected=list.value,all=state?.jobs||[];
    list.replaceChildren(new Option('새로 시작',''));
    for(const j of all.filter(j=>j.status==='paused')){
      list.add(new Option(j.id.slice(0,8)+' · '+intervals[j.interval]+' · '+j.symbols.join(', '),j.id,false,j.id===selected));
    }
    el('jobs').textContent=all.map(jobSummary).join('\n\n');
    jobSelection();
  }
  function jobSelection(){
    const bulk=isBulk(),job=bulk && state?.jobs?.find(j=>j.id===el('job').value && j.status==='paused');
    el('jobs').hidden=!bulk || !state?.jobs?.length;
    el('bulk').hidden=!bulk;
    el('resume').hidden=!job;
    el('resume').textContent=job?jobSummary(job):'';
    el('remote-inputs').hidden=Boolean(job);
    el('base').hidden=Boolean(job) || el('source').value.startsWith('demo');
    el('collect').textContent=job?'선택한 작업 이어 받기':bulk?'나눠 받기 시작':'모의 분봉 조회';
    el('consent').checked=false;
    controls();
  }
  function source(){
    const mode=el('source').value, csv=mode==='csv';
    el('local').hidden=!csv;el('remote').hidden=mode!=='kiwoom' && !isBulk();
    el('example').hidden=mode!=='demo';el('full-example').hidden=mode!=='demo_full';
    el('rights').hidden=mode.startsWith('demo');
    el('consent').checked=el('replace').checked=false;
    const parent=el('parent'), current=parent.value;
    parent.replaceChildren(new Option('새 자료로 저장',''));
    for(const d of state?.datasets||[]){
      if(csv ? d.source==='csv' && d.basis===el('basis').value :
          d.source==='kiwoom_mock' && d.interval===el('interval').value)
        parent.add(new Option('이어 받기 · '+name(d),d.id,false,d.id===current));
    }
    jobs();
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
  function quality(q){
    const full=Array.isArray(q.unknown_dates);
    const dates=(label,values)=>values?.length?label+' '+qty(values.length)+'일 · '+
      values.slice(0,6).join(', ')+(values.length>6?' 외':''):'';
    const session=full?[
      '정규장 · 판단 '+qty(q.decisions||0)+'회 · 달력에 등록된 휴장 '+q.closed_dates.length+
        '일 · 특별장 '+q.special_dates.length+'일 · 종목 정지 '+q.halt_dates.length+'일',
      dates('달력 미확인',q.unknown_dates) || '선택한 평일의 장 운영 일정이 모두 입력되었습니다.',
      dates('휴장',q.closed_dates),dates('특별장',q.special_dates),dates('지원 밖 장 시간',q.unsupported_dates),
      dates('마감 단일가 평가만 사용',q.auction_dates),
      dates('정지로 제외',q.halt_dates),dates('권리변동',q.action_dates),dates('개장 전 미확인',q.late_dates)
    ]:[];
    const execution=full?'분봉 종가와 거래량에 따라 분할 체결을 추정합니다. 실제 체결 내역은 없습니다.':
      '판단 1분 뒤 시작하는 봉의 시가로 최대 1주 체결을 가정합니다. 거래량이 없으면 체결하지 않습니다.';
    el('quality').classList.toggle('partial',Boolean(q.blocked || q.unknown_dates?.length ||
      q.missing_dates?.length || q.incomplete_dates?.length || q.unsupported_dates?.length));
    el('quality').textContent=[
      q.blocked?q.reason:'',
      ...session,
      q.blocked?'':'공통 거래일 '+q.usable_days+'일 · 거래량 0인 봉 '+qty(q.zero_volume_minutes)+'개',
      q.blocked?'':(full?'전부 빠진 검사일 ':'전부 빠진 평일 ')+q.missing_dates.length+'일'+(full?'':' (휴장 미확인)')+
        ' · 일부 누락 '+q.incomplete_dates.length+'일 · 누락 봉 '+qty(q.missing_minutes+q.absent_minutes)+'개',
      dates('자료 없는 날짜',q.missing_dates),
      ...(q.missing||[]).slice(0,10).map(r=>r.date+' · '+r.symbol+' · '+r.minutes.length+'개 누락 ('+r.minutes.slice(0,4).join(', ')+')'),
      q.blocked?'':q.reason || (q.token?execution:'최소 4일이 필요합니다.')
    ].filter(Boolean).join('\n');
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
    if(d){
      list.value=d.id;
      if(d.source==='demo')el('mode').value=el('source').value==='demo_full'?'regular':'morning';
    }
    else if(s.datasets.some(r=>r.id===current))list.value=current;
    if(!current || d || list.value!==current)select();
    source();
    if(d)el('message').textContent+=' · 추가 '+qty(d.added)+' · 정정 '+qty(d.changed)+' · 중복 '+qty(d.duplicates);
    if(s.last?.job){
      el('coverage').hidden=false;
      el('coverage').classList.toggle('partial',s.last.job.status==='paused' || s.last.job.missing>0);
      el('coverage').textContent=jobSummary(s.last.job);
    }else if(c?.pages!==undefined){
      el('coverage').hidden=false;
      el('coverage').classList.toggle('partial',!c.complete);
      el('coverage').textContent=[(c.complete?'조회 완료':'부분 수집')+' · '+c.pages+'페이지 · '+c.reason,
        ...c.boundaries.map(b=>b.symbol+' · '+(b.rows?b.first+' ~ '+b.last:'수신 없음')+' · '+qty(b.rows)+'행 · 평일 예상 대비 빈 봉 '+qty(b.missing_slots)),
        '정규장 밖 '+qty(c.outside_session)+' · 범위 밖 '+qty(c.outside_dates)+' · 미완성 '+qty(c.unfinished)+' · 중복 '+qty(c.duplicates)].join('\n');
    }else if(d)el('coverage').hidden=true;
    if(s.quality)quality(s.quality);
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
      // An inspection ends one revision after starting. Another tab may replace
      // its calendar or execution settings even for the same dates and symbols.
      if(action==='prepare')inspectionRevision=s.revision+(s.busy?1:0);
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
  el('demo-full').onclick=()=>request('demo_full');
  el('cancel').onclick=()=>request('cancel');
  el('prepare').onclick=()=>request('prepare',criteria());
  el('dataset').onchange=()=>{el('coverage').hidden=true;select();};
  el('selection').oninput=controls;
  el('mode').onchange=controls;
  el('job').onchange=jobSelection;
  el('file').onchange=el('consent').onchange=controls;
  el('source').onchange=el('basis').onchange=el('interval').onchange=source;
  el('parent').onchange=()=>{el('replace').checked=el('consent').checked=false;controls();};
  el('remote').oninput=e=>{if(e.target!==el('consent'))el('consent').checked=false;controls();};
  el('import').onclick=()=>request('csv',{basis:el('basis').value,parent:el('parent').value||null,replace:el('replace').checked});
  el('collect').onclick=()=>{
    if(!el('consent').checked || !el('pages').checkValidity())return;
    el('consent').checked=false;
    const params={confirmed:true,max_pages:el('pages').valueAsNumber};
    if(isBulk() && el('job').value){
      request('bulk',{...params,job_id:el('job').value});
      return;
    }
    request(isBulk()?'bulk':'kiwoom',{...params,symbols:symbols('codes'),start:el('from').value,end:el('to').value,
      interval:el('interval').value,parent:el('parent').value||null});
  };
  el('calendar').onchange=async()=>{
    const file=el('calendar').files[0];
    if(!file || reading)return;
    reading=true;inspected='';controls();
    try{
      if(file.size>2*1024*1024)throw Error();
      const text=new TextDecoder('utf-8',{fatal:true}).decode(await file.arrayBuffer());
      if(!text.trim())throw Error();
      el('calendar-text').value=text;
      el('error').textContent='';
      el('message').textContent='달력 내용을 불러왔습니다. 공통 거래일 검사에서 형식과 일정을 확인합니다.';
    }catch{
      el('error').textContent='달력을 불러오지 못했습니다. 2 MiB 이하의 UTF-8 CSV를 선택하세요. 입력한 내용은 유지됩니다.';
    }finally{
      el('calendar').value='';reading=false;controls();
    }
  };
  el('attach').onclick=()=>{
    if(el('attach').disabled)return;
    window.dispatchEvent(new CustomEvent('argos-history',{detail:{market:state.selection,token:state.quality.token}}));
  };
  function download(name,blob){
    const link=document.createElement('a');
    link.download=name;link.href=URL.createObjectURL(blob);
    link.click();setTimeout(()=>URL.revokeObjectURL(link.href),5000);
  }
  el('calendar-example').onclick=()=>download('argos-krx-2024-12-30_2025-01-02.csv',
    new Blob([el('calendar-data').textContent+'\n'],{type:'text/csv;charset=utf-8'}));
  el('download').onclick=async()=>{
    const d=item();if(!d || waiting || finished)return;
    waiting=true;controls();
    try{
      const res=await fetch('/history/export?run_id='+d.id,opts());
      if(!res.ok || !res.headers.get('Content-Type')?.startsWith('text/csv'))throw Error();
      download('argos-history-'+d.id+'.csv',await res.blob());
    }catch{el('error').textContent='보관 버전과 파일 저장을 확인하세요.';}
    finally{waiting=false;controls();}
  };
})();
