// UI-only sandbox. No credentials, live routes, remote tools or arbitrary code.
const Studio = (() => {
  'use strict';
  const R = Recipes;
  const q = s => document.querySelector(s);
  const key='stock.studio.demo.v2', haltKey=key+'.pause';
  const fresh=()=>R.bundle(Object.fromEntries(R.modules.map(({id})=>[id,R.initialHistory(id)])),1);
  let stateData=fresh(), raw=null, durable=Boolean(navigator.locks), storageWarning='', saving=false;
  try {
    raw=localStorage.getItem(key);
    if(raw!==null) stateData=R.loadBundle(JSON.parse(raw));
    else {
      // Read v1 once without overwriting the original records.
      const legacy=R.modules.map(({id})=>{
        const item=localStorage.getItem('stock.studio.demo.v1.'+id);
        return [id,item===null?R.initialHistory(id):R.loadHistory(id,JSON.parse(item))];
      });
      stateData=R.bundle(Object.fromEntries(legacy),1);
    }
  } catch(err){
    if(err.name==='SecurityError')durable=false;
    else storageWarning='저장 이력 검증 실패 · 기본값을 미리 보는 중입니다. 원본을 보존하고 적용을 중지했습니다.';
  }
  function readPause(){
    try{return localStorage.getItem(haltKey)==='1';}catch{return false;}
  }
  function setPause(value){
    try{localStorage.setItem(haltKey,value?'1':'0');}catch{durable=false;}
    return value;
  }
  window.addEventListener('storage',ev=>{
    if(ev.key===haltKey || ev.key===null)paused=readPause();
    if(ev.key===key || ev.key===null)storageWarning='다른 탭에서 설정을 변경했습니다. 새로고침 후 다시 적용하세요.';
    render();
  });
  const current = id => stateData.histories[id].at(-1);
  const active = id => current(id).params;
  const drafts = Object.fromEntries(R.modules.map(m=>[m.id,{...active(m.id)}]));
  const changed = id => R.get(id).fields.some(f=>active(id)[f.key]!==drafts[id][f.key]);
  const paired=id=>['trading','features'].includes(id);
  const dirty=id=>paired(id)?changed('trading')||changed('features'):changed(id);
  async function applyDraft(id){
    if(saving || storageWarning)return;
    if(!dirty(id)){message='변경된 값이 없습니다.';return;}
    const version=stateData.version;
    const candidate=JSON.parse(JSON.stringify(drafts));
    saving=true;
    try{
      if(!durable)stateData=R.commit(stateData,id,candidate,version);
      else await navigator.locks.request(key,()=>{
        const stored=localStorage.getItem(key);
        if(stored!==raw){
          storageWarning='저장한 설정이 변경됐습니다. 새로고침 후 다시 적용하세요.';
          return;
        }
        const updated=R.commit(stateData,id,candidate,version);
        const value=JSON.stringify(updated);
        localStorage.setItem(key,value);
        raw=value;
        stateData=updated;
      });
      if(!storageWarning)message='모의 설정 v'+current(id).version+' 적용 완료 · 배포 v'+stateData.version;
    }catch{
      message='적용 실패 · 모델 조합과 브라우저 저장 권한을 확인하세요. 이전 설정을 유지합니다.';
    }finally{saving=false;}
  }
  const labels = {weighted:'가중 조율',sequential:'순차 판단'};
  const label = v => R.providers[v]?.name ?? labels[v] ?? v;
  const signed = new Intl.NumberFormat('ko-KR',{
    signDisplay:'exceptZero',minimumFractionDigits:2,maximumFractionDigits:4
  }).format;
  let focus='selection', message='', incident='order_unknown';
  const sample = {selection:-0.8,trading:0.6,scenario:'increase'};
  const state = id => {
    if (id==='orders' && paused) return tag('중지','warn');
    if (id==='soi') return tag('2건 대기','warn');
    if (['diagnostics','training','auth'].includes(id)) return tag('대기','demo');
    if (id==='broker') return tag('모의','demo');
    return tag('정상');
  };
  function summary(){
    const mode = active('decision'),pct=mode.selection_pct;
    return '<div class="row line"><span>'+label(active('selection').provider)+'　·　'+
       (mode.mode==='weighted'?'선정 '+pct+'% / 매매 '+(100-pct)+'%':'순차 판단')+
       '</span>'+link(6,'의견 조율 →')+'</div>';
  }
  function select(id,f){
    return '<label>'+f.label+'<select data-id="'+id+'" data-field="'+f.key+'">'+
      f.values.map((v,i)=>'<option value="'+i+'" '+(drafts[id][f.key]===v?'selected':'')+'>'+label(v)+f.unit+'</option>').join('')+'</select></label>';
  }
  function controls(id){
    const old=stateData.histories[id].slice(0,-1).reverse();
    const prev = old.length ? '<div class="row rollback"><label>이전 버전 <select id="revision">'+old.map(x=>
      '<option value="'+x.version+'">v'+x.version+'</option>').join('')+'</select></label>'+
      '<button data-studio="restore">초안으로 복원</button></div>':'';
    return '<div class="actions"><button class="primary" data-studio="save" '+(storageWarning?'disabled':'')+'>'+(paired(id)?'두 모듈 함께 적용':'모의 적용')+'</button>'+
      '<button data-studio="reset">변경 취소</button><button data-studio="export">적용본 JSON 저장</button></div>'+
      '<div id="feedback" role="status"><small>'+(message || (dirty(id)?'미적용 초안 · 모의 적용해야 버전이 생성됩니다.':'현재 적용된 모의 설정입니다.'))+'</small></div>'+prev+
      '<small>'+(durable?'배포 v'+stateData.version+' · 이 브라우저에 모듈별 최근 20개 버전을 보관합니다.':'동시 저장을 보장할 수 없어 현재 페이지에서만 적용됩니다.')+'</small>';
  }
  function pipeline(){
    const selected=R.checkpoint(drafts.trading,drafts.features);
    return '<div class="fixture"><label>등록된 모델과 차트 입력 조합<select id="checkpoint">'+
      (!selected?'<option value="" selected disabled>호환되는 조합을 고르세요</option>':'')+
      R.checkpoints.map(([model,minutes,encoder,lookback,name],i)=>
        '<option value="'+i+'" '+(selected===name?'selected':'')+'>'+[model,minutes+'분',encoder,lookback+'봉'].join(' · ')+'</option>').join('')+
      '</select></label><small>적용본 '+stateData.checkpoint+' · '+(selected?'초안 '+selected:'미등록 조합은 적용할 수 없습니다.')+
      '</small><small>조합을 선택하면 매매 판단과 차트·특징 추출의 초안이 함께 바뀝니다.</small></div>';
  }
  function modules(){
    const m=R.get(focus),id=m.id, draft=drafts[id], version=current(id).version;
    const moduleList=['판단','주문','데이터','운영'].map(g=>'<div class="group">'+g+'</div>'+
      R.modules.filter(x=>x.group===g).map(x=>'<button data-module="'+x.id+'" aria-pressed="'+(x.id===id)+'">'+
      '<span>'+x.name+(changed(x.id)?' *':'')+'</span>'+state(x.id)+'</button>').join('')).join('');
    const io='<div class="row"><div><h2>'+m.name+' '+state(id)+'</h2><code>'+m.port+'.v1</code></div>'+
      '<div class="right"><b>'+(id==='features'?active(id).lookback+'개 봉':m.latency)+'</b><small>예시 상태 · 14:35</small></div></div>'+
      '<div class="io"><div><small>입력</small>'+m.input+'</div><div><small>출력</small>'+m.output+'</div></div>';
    const modelDemo=id==='selection'?'<div class="fixture"><div class="row"><b>같은 사건으로 교체 시험</b>'+tag('모의 응답','demo')+'</div>'+
      '<small>005930 · 14:30 KST · 향후 5분 방향 · 판단까지 8초</small>'+
      '<p>적용본　'+label(active(id).provider)+' <b>'+signed(R.providers[active(id).provider].sampleScore)+'</b></p>'+
      (draft.provider===active(id).provider?'<small>제공자를 변경하면 두 결과를 비교할 수 있습니다.</small>':
        '<p>초안　　'+label(draft.provider)+' <b>'+signed(R.providers[draft.provider].sampleScore)+'</b></p>')+
      '<small>두 어댑터의 출력은 signal.v1입니다. 점수는 고정 예시이며 성능 비교용이 아닙니다.</small></div>':'';
    let editor;
    if(id==='decision'){
      const p=active(id);
      editor='<p>'+label(p.mode)+(p.mode==='weighted'?'　·　선정 '+p.selection_pct+'% / 매매 '+(100-p.selection_pct)+'%':'')+'</p>'+link(6,'조율 방식 변경 및 충돌 시험 →');
    } else {
      editor='<div class="fields">'+m.fields.map(f=>select(id,f)).join('')+'</div>'+modelDemo+(paired(id)?pipeline():'')+
        '<details><summary>레시피 JSON · '+(changed(id)?'초안':'적용본')+'</summary><pre>'+JSON.stringify(R.recipe(id,draft,version+Number(changed(id))),null,2)+'</pre></details>'+controls(id);
    }
    return '<div class="studio"><section class="module-list" aria-label="모듈 선택">'+moduleList+'</section>'+
      '<div class="editor"><article>'+io+'</article><article><div class="row"><h2>레시피</h2>'+tag('적용 중 v'+version,'demo')+'</div>'+
      editor+'</article><small>로컬 시안에서 설정과 모의 결과만 변경됩니다. 실제 모델, 증권사, 진단 도구와 연결되지 않습니다.</small></div></div>';
  }
  const scenarios={
    increase:['신규 매수 제안',{}],keep:['관망 제안',{intent:'KEEP'}],
    reduce:['보유분 축소',{intent:'REDUCE'}],empty:['미보유 종목 매도',{intent:'REDUCE',held:false}],
    expired:['선정 방향 점수 만료',{selectionValid:false}],mismatch:['예측 구간 불일치',{aligned:false}],
    missing:['매매 제안 누락',{tradingValid:false}],excluded:['후보에서 제외',{eligible:false}],
    limit:['주문 후 한도 초과',{withinLimits:false}],stale:['시세 단절',{marketReady:false}],
    reduceToLimit:['기존 한도 초과분 축소 · 60주 → 55주',{intent:'REDUCE'}]
  };
  function result(){
    const p=drafts.decision,w=p.selection_pct;
    const x={intent:'INCREASE',eligible:true,marketReady:true,withinLimits:true,held:true,paused,
      aligned:true,tradingValid:true,selectionValid:true,...sample,...scenarios[sample.scenario][1]};
    const d=R.decide(p,x);
    const calc=d.score===null?'가중치 계산 생략':w+'% × ('+signed(x.selection)+') + '+(100-w)+'% × ('+signed(x.trading)+')';
    const conflict = p.mode==='weighted' && x.intent==='INCREASE' && x.tradingValid && x.selection<0 && x.selectionValid && x.aligned;
    return '<div class="row"><b>심사 결과</b>'+tag(conflict?'의견 충돌':'모의 판단',conflict?'warn':'demo')+'</div>'+
      '<div class="verdict '+(d.pass?'pass':'')+'">'+d.label+'</div><div>'+d.reason+'</div>'+
      '<div class="score">'+(d.score===null?'—':signed(d.score))+'</div><div>'+calc+'</div>'+
      '<small>'+(d.score===null?'방향 점수를 사용하지 않았습니다.':'통과 기준 ≥ '+p.threshold.toFixed(2))+'</small>';
  }
  function arbitration(){
    const p=drafts.decision, [mode,,threshold]=R.get('decision').fields;
    const slider=(name,key,min,max)=>'<label class="slider">'+name+'<b id="'+key+'Val">'+signed(sample[key])+'</b>'+
      '<input data-score="'+key+'" type="range" min="'+min+'" max="'+max+'" step="5" value="'+Math.round(sample[key]*100)+'"></label>';
    return '<div class="split judge"><div class="editor"><article><div class="row"><h2>진입 심사 레시피</h2>'+tag('적용 중 v'+current('decision').version,'demo')+'</div>'+
      '<div class="fields">'+select('decision',mode)+(p.mode==='weighted'?select('decision',threshold):'')+'</div>'+
      (p.mode==='weighted'?'<div class="row"><b id="leftWeight">선정 '+p.selection_pct+'%</b><b id="rightWeight">매매 '+(100-p.selection_pct)+'%</b></div>'+
        '<input aria-label="종목 선정 영향력" type="range" min="0" max="100" step="1" id="weight" value="'+p.selection_pct+'">'+
        '<small>두 값은 항상 합계 100%입니다. 영향력은 수익 확률이나 투자 비중과 다릅니다.</small>':
        '<p>선정은 후보 등록에만 사용하고 매매 모델이 진입을 제안합니다.</p>')+
      controls('decision')+'</article><article><div class="row"><h2>충돌 시험</h2><button class="pick" data-studio="sample">예시 초기화</button></div>'+
      '<label>시나리오<select id="scenario">'+Object.entries(scenarios).map(([k,[v]])=>'<option value="'+k+'" '+(k===sample.scenario?'selected':'')+'>'+v+'</option>').join('')+'</select></label>'+
      '<small>기본 예시 · 같은 종목과 시각, 향후 5분 기준. 아래 값은 테스트 전용입니다.</small>'+
      (p.mode==='weighted'?slider('선정 방향 점수','selection',-100,100)+slider('매수 제안 강도','trading',5,100):'<p>순차 판단에서는 두 방향 점수를 사용하지 않습니다.</p>')+'</article></div>'+
      '<div class="editor"><article aria-live="polite" id="result">'+result()+'</article>'+
      box('변경할 수 없는 조건','<ul><li>매매 제안이 없으면 진입하지 않습니다.</li><li>뉴스 점수로 매도를 만들거나 위험 축소를 막지 않습니다.</li><li>주문 중지, 시세 단절 및 고정 한도가 우선합니다.</li></ul><small>심사 통과 후에도 자산 배분과 주문 검사가 남습니다. 실제 주문은 전송되지 않습니다.</small>')+
      '</div></div>';
  }
  const events={
    order_unknown:['주문 응답 유실','주문 관리','신규 주문 차단','전송 결과를 미확인으로 기록합니다.','주문·체결·미체결 내역을 대조합니다. 같은 주문을 재전송하지 않습니다.','대조가 안 되면 운영자에게 확인을 요청합니다.'],
    feed_disconnected:['실시간 시세 단절','시세 수집','해당 종목 주문 차단','마지막 정상 수신 시각을 확인합니다.','1초, 2초, 4초 후 재구독을 시도하고 누락된 봉을 보충합니다.','복구 시 해당 사건만 해제합니다. 다른 중지 사유를 확인합니다.'],
    selection_error:['분석 응답 시간 초과','종목 선정','새 후보 추가 보류','신호를 기권으로 기록합니다.','기존 보유 종목과 미체결 감시를 계속합니다.','유효한 분석 결과를 확인합니다.'],
    trading_error:['매매 모델 오류','매매 판단','해당 종목 주문 차단','해당 종목의 제안 생성을 중지합니다.','이전 신호를 재사용하지 않습니다.','정상 응답과 입력 상태를 확인합니다.'],
    risk_error:['위험 모델 오류','위험 관리','신규 주문 차단','미검증 주문은 차단합니다.','계좌 대조를 계속합니다.','위험 검사를 복구하고 재개를 승인합니다.'],
    ledger_error:['원장 저장 실패','기록·모니터링','신규 주문 차단','미기록 가능성이 있는 구간을 표시합니다.','저장소를 복구하고 잔고와 체결을 대조합니다.','운영자가 확인한 뒤 재개합니다.']
  };
  function incidents(){
    const [title,mod,status,...steps]=events[incident],tool=active('diagnostics').tool;
    return '<div class="note">장애 대응 모의 재생 · 실제 로그를 읽거나 외부 AI에 전송하지 않습니다.</div>'+
      '<div class="split">'+box('사건 선택','<select aria-label="장애 시나리오" id="incident">'+Object.entries(events).map(([k,[v]])=>'<option value="'+k+'" '+(incident===k?'selected':'')+'>'+v+'</option>').join('')+'</select>'+
        '<div class="row line">'+mod+tag(status,'warn')+'</div><ol class="steps">'+steps.map(s=>'<li>'+s+'</li>').join('')+'</ol>')+
      box('진단 도구 · '+tool,'<code>'+incident+'</code><p>'+title+'</p><p>'+(tool==='로컬 규칙'?'외부 진단이 꺼져 있습니다.':'비식별 사건 요약으로 원인과 점검 항목을 요청하는 설정입니다. 이 시안은 실행하지 않습니다.')+'</p>'+
      '<button data-module="diagnostics">진단 레시피 변경</button>')+'</div>'+
      box('권한 경계',table(['처리 주체','허용 범위'],[['시스템 제어','송신 차단 · 재연결 · 상태 대조'],['진단 도구','원인 가설 · 재현 방법 · 패치 제안'],['운영자','배포 승인 · 한도 변경 · 실전 재개']]));
  }
  function refreshScore(){
    const p=drafts.decision;
    if(q('#leftWeight')){
      q('#leftWeight').textContent='선정 '+p.selection_pct+'%';
      q('#rightWeight').textContent='매매 '+(100-p.selection_pct)+'%';
    }
    for(const k of ['selection','trading'])q('#'+k+'Val').textContent=signed(sample[k]);
    q('#result').innerHTML=result();
    q('#feedback small').textContent=changed('decision')?'미적용 초안 · 모의 적용해야 버전이 생성됩니다.':'현재 적용된 모의 설정입니다.';
  }
  document.addEventListener('input',({target:t})=>{
    if(t.id==='weight')drafts.decision.selection_pct=Number(t.value);
    else if(t.dataset.score)sample[t.dataset.score]=Number(t.value)/100;
    else return;
    message='';refreshScore();
  });
  document.addEventListener('change',({target:t})=>{
    const {id,field}=t.dataset;
    if(field){
      const f=R.get(id).fields.find(f=>f.key===field);
      drafts[id][field]=f.values[Number(t.value)];
    }else if(t.id==='checkpoint'){
      const [model,interval_minutes,encoder,lookback]=R.checkpoints[Number(t.value)];
      drafts.trading={model,interval_minutes};drafts.features={encoder,lookback};
    }else if(t.id==='scenario')sample.scenario=t.value;
    else if(t.id==='incident')incident=t.value;
    else return;
    message='';render();
    q(field?'[data-field="'+field+'"]':'#'+t.id)?.focus({preventScroll:true});
  });
  document.addEventListener('click',async e=>{
    const b=e.target.closest('button'); if(!b)return;
    const {module,studio,page}=b.dataset;
    if(page!==undefined){message='';return;}
    if(module){
      focus=module;message='';
      if(index!==3){location.hash='modules';return;}
      render();
      if(matchMedia('(max-width: 1000px)').matches)q('.editor').scrollIntoView();
      return;
    }
    if(!studio)return;
    const id=index===6?'decision':focus;
    message='';
    if(studio==='sample')Object.assign(sample,{selection:-0.8,trading:0.6,scenario:'increase'});
    if(studio==='save')await applyDraft(id);
    else if(studio==='reset'){
      for(const item of paired(id)?['trading','features']:[id])drafts[item]={...active(item)};
    }
    else if(studio==='restore'){
      const prev=stateData.histories[id].find(x=>x.version===Number(q('#revision').value));
      drafts[id]={...prev.params};message='v'+prev.version+'을 불러왔습니다. 확인 후 모의 적용하세요.';
    } else if(studio==='export'){
      const r=current(id).snapshot;
      const a=document.createElement('a');
      a.href=URL.createObjectURL(new Blob([JSON.stringify(r,null,2)],{type:'application/json'}));
      a.download=id+'-v'+r.version+'.json';a.click();
      setTimeout(()=>URL.revokeObjectURL(a.href),1000);return;
    }
    render();
  });
  return {modules,arbitration,incidents,summary,readPause,setPause,warning:()=>storageWarning};
})();
