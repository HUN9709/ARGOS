'use strict';
(() => {
  const el = k => document.getElementById('fw-' + k);
  if (!el('panel') || token === 'offline') return;
  const node = (tag, text) => {
    const item = document.createElement(tag);
    if (text !== undefined) item.textContent = text;
    return item;
  };
  const labels = {cash:'현금 (무이자)', rule:'고정 규칙', scaled:'단순 축소', risk_q:'위험 Q', trade_q:'매매 Q', hold:'단순 보유'};
  const stages = {walk:'순차 검증',final:'최종 평가'};
  const statuses = {complete:'완료', interrupted:'중단', running:'진행 중', failed:'실패', cancelled:'취소'};
  const presets = {84:[24,8,15,20],252:[84,21,21,42],756:[126,42,126,84],1260:[252,42,126,126]};
  const days = ['days','train_days','validation_days','test_days','holdout_days','gap_days'];
  const fields = {
    days:['전체 일수',4,1260],train_days:['학습일',1,1260],validation_days:['검증일',1,1260],
    test_days:['회차별 평가일',1,1260],holdout_days:['최종 평가일',1,1260],gap_days:['구간 사이 공백일',0,1260],
    seed:['자료 시드',0,2147483647],epochs:['학습 반복 수',1,20],
    fee_bps:['거래 수수료 (bp)',0,100], tax_bps:['매도세 (bp)',0,100], slippage_bps:['슬리피지 (bp)',0,100],
    impact_bps:['시장 충격 (bp)',0,100],latency_ms:['체결 지연 (ms)',0,60000],
    tolerance_bps:['노출 허용 차이 (bp)',0,1000], min_days:['최소 평가일',1,1260],
    min_trades:['시드별 최소 체결',1,10000], min_edge_bps:['최소 개선폭 (bp)',0,1000]
  };
  for (const [k,[name,min,max]] of Object.entries(fields)) {
    const label = node('label',name), input = node('input');
    Object.assign(input,{type:'number',id:'fw-'+k,required:true,step:1,min,max});
    label.append(input);
    el(days.includes(k) || ['seed','epochs'].includes(k) ? 'period' : 'options').append(label);
  }
  const keys = [...Object.keys(fields),'policy','window'];
  const num = v => Number.isFinite(v) ? v.toLocaleString('ko-KR',{maximumFractionDigits:3}) : '—';
  const bp = v => Number.isFinite(v) ? num(v)+'bp' : '산출 불가';
  const id = v => typeof v==='string' && /^[a-f0-9]{32}$/.test(v);
  const val = () => Object.fromEntries(keys.map(k=>[k,fields[k]?el(k).valueAsNumber:el(k).value]));
  const equal = (a,b) => keys.every(k => a?.[k] === b?.[k]);
  const label = () => el('label').value.trim();
  const long = t => {const s=node('span',t); s.className='fw-wrap'; return s;};
  let state, dirty=false, waiting=false, timer, view='returns', lastID;
  const sourceName={kiwoom_mock:'키움 모의',demo:'합성 예제',csv:'CSV',synthetic:'합성 시세'};
  let market=null, datasetToken='';
  const sameMarket=(a,b)=>a?.id===b?.id && a?.start===b?.start && a?.end===b?.end &&
    a?.symbols.join()===b?.symbols.join() && a?.snapshot===b?.snapshot &&
    a?.version===b?.version && a?.calendar?.digest===b?.calendar?.digest &&
    a?.interval_minutes===b?.interval_minutes && a?.day_digests.join()===b?.day_digests.join();
  function form(config,name) {
    for (const k of keys) el(k).value=config[k];
    el('label').value=name;
    const p=presets[config.days];
    el('preset').value=p && p.every((v,i)=>config[days[i+1]]===v) ? config.days:'manual';
  }
  function schedule(c) {
    const base=c.train_days+c.validation_days+2*c.gap_days, n=c.days-c.holdout_days-base;
    const count=Math.ceil(n/c.test_days);
    const valid=label() && Object.keys(fields).every(k=>el(k).validity.valid && Number.isInteger(c[k]))
      && n>=c.test_days && count<=31;
    el('ruler').replaceChildren();
    el('schedule').textContent=valid ? '순차 검증 '+count+'회 · 평가 '+n+'일 · 최종 '+c.holdout_days+'일 봉인':'실험 조건을 확인하세요';
    el('legend').textContent=valid ? '첫 회차 기준 · 학습 '+c.train_days+'일 / 검증 '+c.validation_days+
      '일 / 두 공백 각 '+c.gap_days+'일 / 순차 평가 / 최종 평가. 학습 시드 7, 19, 43을 모두 사용합니다.'
      :'모든 입력 범위와 실험 이름을 확인하세요. 학습·검증·공백 두 번·평가·최종 일수의 합은 전체 일수 이하이며 순차 검증은 최대 31회입니다.';
    if (valid) {
      for (const [v,color] of [[c.train_days,'#225bc7'],[c.gap_days,'#d3deec'],[c.validation_days,'#67a8ed'],
                               [c.gap_days,'#d3deec'],[n,'#0f9184'],[c.holdout_days,'#dfa735']]) {
        if (!v) continue;
        const s=node('span');s.style.flex=String(v);s.style.backgroundColor=color;el('ruler').append(s);
      }
    }
    const limit=Number(market?.dates[c.days-c.holdout_days-1]?.replaceAll('-',''));
    const trials=market ? Math.max(...market.symbols.map(symbol=>state?.history.filter(r=>
      r.phase==='walk' && r.limit===limit && r.symbols?.includes(symbol)).length||0)) :
      state?.history.filter(r=>!r.data_id && r.phase==='walk' && r.config.seed===c.seed
      && r.config.days-r.config.holdout_days===c.days-c.holdout_days).length||0;
    el('budget').textContent='같은 자료 시도 '+trials+' / '+(state?.max_trials||5);
    return Boolean(valid);
  }
  function controls() {
    const cfg=val(),r=state?.registration, valid=schedule(cfg);
    const busy=!state || waiting || state.busy || finished;
    const same=valid && r && r.label===label() && equal(cfg,r.config)
      && sameMarket(market,r.plan.market);
    for(const key of ['days','seed','preset'])el(key).disabled=!!market;
    el('synthetic').hidden=!market;
    el('synthetic').disabled=busy;
    el('source').textContent=market ? sourceName[market.source]+' · '+market.id.slice(0,8)+' · '+
      market.symbols.join(', ')+' · '+market.dates[0]+' ~ '+market.dates.at(-1)+' · 공통 '+market.dates.length+
      (market.liquidity ? '일 · 정규장 '+market.interval_minutes+'분 간격 · 매분 종가 기준 · 참여율 '+
        num(market.liquidity.participation_bps/100)+'% · 분당 최대 '+market.liquidity.max_slice+
        '주 · 고저 차이의 '+num(market.liquidity.range_bps/100)+'% 추가 비용 · 달력 '+market.calendar.digest.slice(0,8) :
        '일. 오전 55분만 사용하며 판단 1분 뒤 봉의 시가로 최대 1주 체결을 가정합니다.')+
      (!datasetToken?' 새 실험을 등록하려면 과거 시세에서 다시 검사하세요.':'') :
      '합성 시세 · 가상 3종목을 09시 15분부터 5분마다 관찰합니다. 자료 시드를 고정하면 같은 시세로 설정을 비교할 수 있습니다.';
    el('fields').disabled=busy;
    el('refresh').disabled=waiting || finished;
    el('register').disabled=busy || !valid || (!!market && !datasetToken);
    el('walk').disabled=busy || !same || state?.next_action!=='walk';
    el('cancel').disabled=waiting || !state?.busy || finished;
    el('export').disabled=busy || !state?.report;
    el('copy').disabled=busy || !state?.selected;
    const ready=state?.next_action==='final' && state.selected===state.source;
    el('confirm').disabled=busy || !same || !ready;
    el('final').disabled=busy || !same || !ready || !el('confirm').checked;
    el('frozen').textContent=r ? '등록됨 · '+r.label+' · '+r.id.slice(0,10)+' · '+
      (same ? (state.next_action==='register' ? '새 실험은 조건을 다시 등록하세요.':'입력과 등록 조건 일치') :
       '조건이 달라졌습니다. 다시 등록하면 이전에 봉인한 모델로 최종 평가를 할 수 없습니다.') :
      '조건을 먼저 등록하세요. 중지하거나 실패한 시도도 기록됩니다.';
    for (const b of el('history').querySelectorAll('button')) b.disabled=busy;
  }
  function table(parent,headers,rows,selected=-1) {
    const box=node('div'), t=node('table'),theader=t.createTHead().insertRow(),body=t.createTBody();
    box.className='fw-scroll';box.tabIndex=0;
    for (const name of headers) {const th=node('th',name);th.scope='col';theader.append(th);}
    for (const [i,values] of rows.entries()) {
      const tr=body.insertRow();if(i===selected)tr.className='fw-current';
      for (const value of values) {
        const td=tr.insertCell();
        if (value instanceof Node) {
          td.append(value);
          if(value.className==='fw-wrap')td.className='fw-long';
        } else td.textContent=value;
      }
    }
    box.append(t);parent.append(box);
  }
  function benchmark(target, data) {
    const box=node('div'), summary=node('div');
    box.id='fw-benchmark';
    summary.className='fw-benchmark-summary';
    summary.append(node('strong',sourceName[data.source]||'출처 미확인'),
      node('span',data.start+' ~ '+data.end+' · 평가 '+num(data.days)+'일'));
    box.append(summary);
    const meta=[data.symbols.join(', ')];
    if(data.data_id)meta.push('자료 '+data.data_id.slice(0,8));
    if(data.skipped_days!=null)meta.push('원자료에서 제외한 거래일 '+num(data.skipped_days)+'일');
    box.append(node('p',meta.filter(Boolean).join(' · ')));
    if(data.warnings.length) {
      const warnings=node('ul');
      warnings.className='fw-warnings';
      for(const message of data.warnings)warnings.append(node('li',message));
      box.append(warnings);
    }
    const metric=(v,unit,sign=false)=>Number.isFinite(v) ? (sign && v>0?'+':'')+num(v)+unit : '—';
    const columns=['전략','순수익률','수익률 범위','보유 대비','최대 낙폭','비용','체결','무거래 / 전체 시드'];
    table(box,columns,data.rows.map(r=>[
      labels[r.strategy],metric(r.return_pct,'%'),metric(r.low_pct,'%')+' ~ '+metric(r.high_pct,'%'),
      metric(r.excess_hold_pp,'%p',true),metric(r.max_drawdown_pct,'%'),metric(r.costs,'원'),
      metric(r.fills,'건'),num(r.idle_seeds)+' / '+num(r.seeds)
    ]));
    for(const td of box.querySelectorAll('td'))td.dataset.label=columns[td.cellIndex];
    box.append(node('p','순수익률·최대 낙폭·비용·체결은 시드별 결과의 중앙값입니다. 범위는 최솟값부터 최댓값까지입니다. '+
      '보유 대비는 같은 시드의 순수익률에서 단순 보유 수익률을 뺀 차이의 중앙값입니다. '+
      '현금은 이자를 받지 않습니다. 표의 순서는 성과 순위나 투자 추천을 의미하지 않습니다.'));
    target.append(box);
  }
  function detail() {
    const report=state.report, target=el('detail');
    target.replaceChildren();
    for(const b of el('tabs').children) b.setAttribute('aria-pressed',String(view===b.dataset.fwView));
    if(view==='returns') {
      target.append(node('p','각 평가 구간은 같은 초기 자본에서 시작합니다. 일별 순수익률을 연결하고, 일말 평가액으로 최대 낙폭을 계산했습니다. 비용은 구간별 원화 합계입니다.'));
      const slices=report.rows[0].requested_qty!==undefined;
      if(slices)target.append(node('p','체결 건수에는 분할 체결이 포함됩니다. 미체결 수량은 주문별 만료 잔량이며, 부분 체결은 일부만 채운 주문 수입니다.'));
      table(target,['전략','시드','체결 건수','순수익률 (%)','최대 낙폭 (%)','평균 노출 (%)','비용 (원)','청산 실패',
        ...(slices?['주문 (주)','체결 (주)','미체결 (주)','부분 체결 주문']:[])],
        report.rows.map(a=>[labels[a.strategy],a.seed,a.fills,num(a.return_pct),num(a.max_drawdown_pct),num(a.avg_invested_pct),num(a.costs),a.liquidation_failures,
          ...(slices?[a.requested_qty,a.filled_qty,a.unfilled_qty,a.partial_orders].map(num):[])]));
    } else if (view==='benchmark') {
      benchmark(target,state.benchmark);
    } else if (view==='diagnosis') {
      target.append(node('h3','현재 실행 · 매매 Q'));
      table(target,['회차','시드','체결','판단과 체결 근거'],report.folds.flatMap(f=>f.trade.map(t=>[f.number,t.seed,t.fills,long(t.reason)])));
      if(report.reference) {
        target.append(node('h3','기존 6일 합성 실험 재현'),node('p','기존 계좌의 후보와 Q값을 대조했습니다. 비용과 반복 횟수에 따른 체결 수를 비교합니다. 위 장기 실험과는 별도 자료입니다.'));
        table(target,['시드','기본','비용 0배','비용 2배','학습 1회','학습 24회','기본 학습 진단'],report.reference.map(r=>
          [r.seed,...r.retrained.map(s=>s.fills),long(r.reason)]));
        const example=report.reference[0]?.example;
        if(example){
          target.append(node('h3','같은 상태에서 선택이 갈린 사례'));
          target.append(node('p',example.example.at.slice(0,16).replace('T',' ')+' · '+example.example.symbol+
            ' · 상태 '+example.key+' · Q값은 학습된 행동 점수입니다. 사후에 관측한 수익률과 다를 수 있습니다.'));
          for(const row of report.reference){
            const s=row.example,q=s.q_micro_bps;
            target.append(node('p','시드 '+row.seed+' · 관망 '+num(q.keep/1000000)+'bp / 매수 '+num(q.enter/1000000)+
              'bp → '+(s.action==='enter'?'매수':'관망')));
          }
        }
      }
    } else if (view==='risk') {
      target.append(node('p','검증 구간에서 위험 Q의 평균 노출에 가장 가까운 축소 비율을 고릅니다. 평가 구간에서 노출 차이가 크거나 거래가 없으면 효과 판정을 보류합니다.'));
      const items=report.folds.flatMap(f=>f.risk.map(s=>({...s,n:f.number})));
      table(target,['회차','시드','축소 후 비율','노출 차이','증액 제안','규칙 / 축소 / 위험 Q (주)','판정 근거'],items.map(r=>
        [r.n,r.seed,num(r.scale_bps/100)+'%',bp(r.exposure_gap_bps),r.proposal_count,
         [r.quantities.qty,r.quantities.scaled_qty,r.quantities.risk_qty].join(' / '),long(r.reason)]));
      target.append(node('h3','독립 계좌별 하방 위험'),node('p','하위 5%는 가장 낮은 일별 수익률의 평균입니다. 손익 차이는 각 비교 전략에서 위험 Q 손익을 뺀 금액입니다.'));
      table(target,['회차','시드','전략','노출 (%)','낙폭 (%)','최악의 날 (%)','하위 5% (%)','손익 차이 (원)'],items.flatMap(r=>
        ['rule','scaled','risk_q'].map(k=>{const o=r.outcomes[k];return [r.n,r.seed,labels[k],num(o.exposure_pct),num(o.max_drawdown_pct),num(o.worst_day_pct),num(o.tail_return_pct),num(o.profit-r.outcomes.risk_q.profit)];})));
    } else if(view==='folds') {
      table(target,['회차','학습','검증','평가','시드별 모델 지문'],report.folds.map(f=>
        [f.number,f.train.join(' ~ '),f.validation.join(' ~ '),f.test.join(' ~ '),long(f.models.map(m=>m.seed+' · '+m.model_id.slice(0,10)).join(' / '))]));
      target.append(node('p','평가 구간은 중복되지 않습니다. 다음 회차에서는 그때까지 공개된 과거 자료가 학습에 포함될 수 있습니다.'));
    } else {
      target.append(node('p','첫 평가 구간 · '+labels[report.trace[0].strategy]+' 시드 7. 매매 Q가 체결되지 않으면 고정 규칙의 체결 사례를 우선 표시합니다. 보상은 다음 시점까지 계좌 평가액의 변화입니다.'));
      table(target,['판단 시각','가용 현금 (원)','체결','보유 주수 전 → 후','순자산 전 → 후 (원)','보상 (bp)'],report.trace.map(t=>{
        const qty=x=>Object.values(x.positions).reduce((a,b)=>a+b,0);
        return [t.at.slice(0,16).replace('T',' '),num(t.before.available),t.fills.length,qty(t.before)+' → '+qty(t.after),num(t.before.equity)+' → '+num(t.after.equity),num(t.reward_bps)];
      }));
      if(report.rows[0].requested_qty!==undefined){
        const fills=report.trace.flatMap(t=>t.fills);
        if(fills.length)table(target,['분봉 마감','종목','방향','거래량','한도','체결','직후 잔량','종가','체결가','슬리피지 (원)','충격 (원)'],
          fills.map(f=>[f.available.slice(11,16),f.symbol,f.side==='buy'?'매수':'매도',...[f.bar_volume,f.depth,f.qty,f.remaining,f.reference,f.price,f.slippage,f.impact].map(num)]));
      }
    }
  }
  function results() {
    const r=state.report;
    el('results').hidden=!r || state.busy;
    el('benchmark-tab').hidden=!state.benchmark?.rows?.length;
    if(el('results').hidden)return;
    if(view==='benchmark' && el('benchmark-tab').hidden)view='returns';
    const item=state.history.find(h=>h.id===r.run_id);
    el('title').textContent=stages[r.phase]+' · '+item.label;
    el('id').textContent='실행 '+r.run_id+' · 모델 구성 '+r.selection_id.slice(0,16)+' · 외부 요청 0건';
    el('metrics').replaceChildren();
    for(const [k,v] of [['평가 거래일',r.days+'일'],['매매 Q 개선폭 중앙값',bp(r.metrics.median_edge_bps)],
        ['비교 가능한 위험 실험',r.matched+' / '+r.comparisons],['무거래 시드',r.metrics.zero_trade_seeds.join(', ')||'없음']]) {
      const c=node('div',k);c.append(node('b',v));el('metrics').append(c);
    }
    el('reason').textContent=(r.dataset?sourceName[r.dataset]+' · '+r.data_id.slice(0,8)+
      (r.rows[0].requested_qty!==undefined?' · 분봉 종가와 거래량 기준 분할 체결 가정 · ':' · 분봉 시가 가정 · '):'합성 연구 전용 · ')+r.metrics.reason+' 매매 Q와 규칙의 일별 차이를 같은 시드끼리 계산합니다. 구간별 자산은 독립적이며 운영 승격은 없습니다.'+
      (r.metrics.ci95_bps ? ' 95% 구간 '+r.metrics.ci95_bps.map(bp).join(' ~ ')+' · 보정 p값 '+num(r.metrics.p_holm):'');
    detail();
  }
  function compare() {
    const a=state.history.find(h=>h.id===state.selected),b=state.history.find(h=>h.id===el('against').value);
    const box=el('delta');box.replaceChildren();
    if(!a || !b)return;
    const aligned=a.input_id===b.input_id && a.phase===b.phase && a.config.seed===b.config.seed && days.every(k=>a.config[k]===b.config[k]);
    const changed=keys.filter(k=>a.config[k]!==b.config[k]).map(k=>(fields[k]?.[0]||({policy:'장 종료',window:'학습 방식'})[k])+' '+b.config[k]+' → '+a.config[k]);
    box.append(node('p',(aligned?'같은 평가 구간입니다. 현재 결과에서 비교 실행의 수익률을 뺍니다.':'자료 또는 구간이 달라 수익률 차이를 계산하지 않습니다.')+' '+(changed.join(' · ')||'동일한 설정입니다.')));
    table(box,['전략','시드','현재 (%)','비교 (%)','차이 (%p)'],a.rows.map(x=>{
      const y=b.rows.find(t=>t.strategy===x.strategy&&t.seed===x.seed);
      return [labels[x.strategy],x.seed,num(x.return_pct),num(y.return_pct),aligned?num(x.return_pct-y.return_pct):'—'];
    }));
  }
  function history() {
    const box=el('history'), against=el('against'), selected=against.value;
    box.replaceChildren();against.replaceChildren(new Option('비교할 실행 선택',''));
    if(state.history.length) table(box,['실험','유형','시작 시각','자료 / 시드','학습 반복','평가일','개선폭','상태'],state.history.map(h=>{
      let action=statuses[h.status];
      if(h.status==='complete'){
        action=node('button',h.id===state.selected?'선택됨':'열기');action.dataset.run=h.id;
        action.onclick=()=>request('select',{run_id:h.id});
        if(h.id!==state.selected)against.add(new Option(h.label+' · '+stages[h.phase]+' · '+h.id.slice(0,8),h.id));
      }
      return [long(h.label+' · '+h.id.slice(0,8)),stages[h.phase],h.started_at.slice(0,19).replace('T',' '),
              h.data_id?sourceName[h.dataset]+' '+h.data_id.slice(0,6):h.config.seed,h.config.epochs,h.days||'—',bp(h.metrics?.median_edge_bps),action];
    }),state.history.findIndex(h=>h.id===state.selected));
    else box.append(node('p','저장된 실행이 없습니다.'));
    el('comparison').hidden=against.options.length<2||!state.selected||state.busy;
    if(Array.from(against.options).some(o=>o.value===selected))against.value=selected;
    compare();
  }
  function draw(s) {
    if(s.order_enabled!==false || !Number.isInteger(s.revision) || !Array.isArray(s.history)
      || (s.report && (s.report.run_id!==s.selected || s.report.promoted!==false || s.report.external_requests!==0)))throw Error();
    state=s;
    if(!dirty){
      const registered=s.registration?.plan.market||null;
      if(!sameMarket(registered,market))datasetToken='';
      market=registered;
      form(s.registration?.config||s.defaults,s.registration?.label||'기본 전략 비교');
    }
    if(lastID!==s.source || s.source!==s.selected){el('confirm').checked=false;lastID=s.source;}
    el('status').textContent=s.busy?'검증 중 '+s.progress+'%':(market?sourceName[market.source]:'합성 시세')+' · 주문 잠금';
    el('message').textContent=s.message;el('error').textContent=s.error;
    el('progress').hidden=!s.busy;el('progress').value=s.progress;
    el('seal').hidden=s.next_action!=='final'||s.busy;
    if(!el('seal').hidden) el('warning').textContent=(s.source!==s.selected?'아래 이력에서 해당 순차 실행을 먼저 여세요. ':'')+s.registration.label+' · 순차 실행 '+s.source.slice(0,10)+'의 고정 모델로 마지막 '+s.registration.config.holdout_days+'일을 평가합니다. 새 조건을 등록하면 기존 최종 평가를 실행할 수 없습니다.';
    results();history();
  }
  const options=()=>({cache:'no-store',redirect:'error',signal:AbortSignal.timeout(30000),headers:{'X-Argos-Session':token}});
  async function request(action,data={}) {
    if(finished || waiting || (action&&!state))return;
    clearTimeout(timer);waiting=true;controls();
    try {
      const opts=options();
      if(action){opts.method='POST';opts.headers['Content-Type']='application/json';opts.body=JSON.stringify({revision:state.revision,action,...data});}
      const res=await fetch('/forward',opts), s=await res.json();
      if(!res.ok)throw new Error(s.error||'입력한 조건과 최신 등록 정보를 확인하세요.');
      if(action==='register')dirty=false;
      draw(s);
    } catch(e) {
      state=null;el('status').textContent='상태 확인 필요';
      el('error').textContent=(/[가-힣]/.test(e.message)?e.message:'연결 또는 응답을 확인하세요.')+' 상태 새로고침 후 다시 시도하세요.';
      for(const k of ['results','comparison','seal','progress'])el(k).hidden=true;
      el('history').replaceChildren();
    } finally {
      waiting=false;controls();
      if(state?.busy)timer=setTimeout(()=>request(),800);
    }
  }
  el('preset').onchange=()=>{
    const length=el('preset').value,preset=presets[length];
    if(preset){[length,...preset,1].forEach((n,i)=>{el(days[i]).value=n;});dirty=true;controls();}
  };
  el('fields').oninput=e=>{
    dirty=true;el('confirm').checked=false;
    if(days.some(k=>e.target===el(k)))el('preset').value='manual';
    controls();
  };
  el('confirm').onchange=controls;
  el('register').onclick=()=>request('register',{label:label(),config:val(),...(market?{dataset_token:datasetToken}:{})});
  el('synthetic').onclick=()=>{
    market=null;datasetToken='';dirty=true;el('confirm').checked=false;
    form(state.defaults,'기본 전략 비교');el('status').textContent='합성 시세 · 주문 잠금';controls();
  };
  window.addEventListener('argos-history',e=>{
    el('panel').open=true;
    el('panel').scrollIntoView({block:'start'});
    if(waiting || state?.busy){el('error').textContent='진행 중인 작업이 끝나면 자료를 다시 선택하세요.';return;}
    market=e.detail.market;datasetToken=e.detail.token;dirty=true;
    const n=market.dates.length;
    const [train,valid,test,final]=presets[n]||[.32,.10,.16,.2].map(p=>Math.max(1,Math.floor(n*p)));
    const gap=n>=12?1:0;
    const load=()=>{
      form({...state.defaults,days:n,train_days:train,validation_days:valid,test_days:test,holdout_days:final,gap_days:gap},
        sourceName[market.source]+' '+n+'일 비교');
      el('confirm').checked=false;
      el('status').textContent=sourceName[market.source]+' · 주문 잠금';controls();
    };
    if(state)load();else request().then(()=>{if(state)load();});
  });
  el('walk').onclick=()=>request('walk',{registration_id:state.registration.id});
  el('final').onclick=()=>{
    const item=state.history.find(h=>h.id===state.source);
    if(item&&el('confirm').checked)request('final',{source:item.id,selection_id:item.selection_id,registration_id:state.registration.id});
  };
  el('copy').onclick=()=>{
    const item=state.history.find(h=>h.id===state.selected);
    if(item.data_id!==market?.id || (market && (item.symbols.join()!==market.symbols.join() || item.config.days!==market.dates.length))){
      el('error').textContent='같은 자료, 종목, 일수에서만 설정을 불러올 수 있습니다. 먼저 실험에 사용할 자료를 선택하세요.';return;
    }
    form(item.config,item.label);dirty=true;el('confirm').checked=false;controls();
  };
  el('cancel').onclick=()=>request('cancel');
  el('refresh').onclick=()=>request();
  el('against').onchange=compare;
  for(const b of el('tabs').children)b.onclick=()=>{view=b.dataset.fwView;detail();};
  el('export').onclick=async()=>{
    const rid=state?.selected;if(!id(rid)||waiting||finished)return;
    waiting=true;controls();
    try {
      const response=await fetch('/forward/export?run_id='+rid,options());
      if(!response.ok)throw Error();
      const raw=await response.text(),archive=JSON.parse(raw), r=archive.report;
      if(finished||r.run_id!==rid||r.promoted!==false||r.external_requests!==0||archive.order_enabled!==false||state.selected!==rid)throw Error();
      const link=node('a');link.download='argos-forward-'+rid+'.json';
      link.href=URL.createObjectURL(new Blob([raw],{type:'application/json'}));
      link.click();setTimeout(()=>URL.revokeObjectURL(link.href),3000);
    } catch {el('error').textContent='실행 기록과 원본을 확인할 수 없습니다.';}
    finally {waiting=false;controls();}
  };
  el('panel').addEventListener('toggle',()=>{if(el('panel').open)request();});
})();
