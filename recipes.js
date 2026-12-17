// Offline catalogue. The browser and Node tests use the same constraints and policy.
const Recipes = (() => {
  'use strict';
  const field = (key, label, values, unit = '', defaultValue = values[0]) =>
    ({key, label, values, unit, defaultValue});
  const model = values => field('model', '모델', values);
  const providers = {
    openai: {name:'OpenAI · GPT 예시',model:'gpt-demo',sampleScore:0.8},
    anthropic: {name:'Anthropic · Claude 예시',model:'claude-demo',sampleScore:0.6}
  };
  const settings = (id, name, group, port, input, output, latency, fields) =>
    ({id, name, group, port, input, output, latency, fields});
  const modules = [
    settings('selection','종목 선정','판단','SelectionPort','모집단과 사건 · universe.v1 + event.v1','후보 · candidates.v1 / 방향 · signal.v1','1.8초',[
      field('provider','제공자',Object.keys(providers)),
      field('ttl_seconds','신호 유효 시간',[300,60,600],'초')]),
    settings('trading','매매 판단','판단','TradingPort','확정 봉과 계좌 · state.v1','행동과 방향 · proposal.v1','24ms',[
      model(['PPO','Recurrent PPO','SAC']),field('interval_minutes','판단 간격',[5,1,15],'분')]),
    settings('decision','의견 조율','판단','DecisionPort','signal.v1 + proposal.v1','진입 심사 · decision.v1','1ms',[
      field('mode','조율 방식',['sequential','weighted']),
      field('selection_pct','종목 선정 영향력',Array.from({length:101},(_,i)=>i),'%',30),
      field('threshold','진입 허용 기준',[0.20,0.10,0.30,0.40])]),
    settings('portfolio','자산 배분','판단','PortfolioPort','심사를 통과한 제안 · decision.v1','계좌 목표 비중 · targets.v1','2ms',[
      field('method','배분 방법',['균등 배분','변동성 반비례']),field('max_names','보유 종목 수 상한',[10,5,15],'개')]),
    settings('risk','위험 관리','주문','RiskPort','targets.v1 + account.v1','한도 검사 결과 · approval.v1','3ms',[
      field('policy','운용 정책',['표준','보수적']),field('alert_pct','낙폭 경고',[3,2,1],'%')]),
    settings('orders','주문 관리','주문','OrderPort','승인·계좌·주문 통지 · approval.v1 + account.v1 + order_event.v1','제출·정정·취소 요청 · order_command.v1','미체결 1건',[
      field('warn_seconds','미체결 알림 대기',[30,60,120],'초')]),
    settings('account','계좌 대조','주문','AccountPort','잔고·미체결·통지 · balance.v1 + order_event.v1','보유·예약·대조 상태 · account.v1','1계좌',[
      field('sync_seconds','정기 대조 간격',[60,30,120],'초')]),
    settings('broker','증권사 연결','주문','BrokerPort','주문과 구독 요청 · order_command.v1 + watch.v1','접수·체결·정정·취소·거절·미확인 · order_event.v1 / 잔고 · balance.v1 / 시세 · tick.v1','외부 호출 0회',[
      field('adapter','응답 형식 예시',['로컬 모의','키움 모의','KIS 모의'])]),
    settings('auth','인증 관리','운영','AuthPort','계좌 별칭 · profile.v1','인증 상태 · auth_status.v1','토큰 미발급',[
      field('expiry_warning_minutes','만료 사전 알림',[30,15,60],'분')]),
    settings('events','뉴스·공시 수집','데이터','EventPort','원문 참조 · source.v1','중복 제거 사건 · event.v1','8건 수집',[
      field('sources','수집 범위',['뉴스 + 공시','공시']),field('dedup_minutes','중복 검사 구간',[30,60,120],'분')]),
    settings('soi','관심 종목 관리','데이터','WatchPort','후보·보유·미체결','구독 변경 · watch.v1','40 / 42 준비',[
      field('capacity','후보 구독 상한',[80,50,100],'종목')]),
    settings('features','차트·특징 추출','데이터','FeaturePort','tick.v1 + account.v1','확정 봉과 특징 · state.v1','60개 봉',[
      field('encoder','특징 추출기',['기술 지표','Kronos-small','Kronos-base']),field('lookback','관찰 길이',[60,120],'봉')]),
    settings('training','학습·평가','데이터','EvaluationPort','시점별 재생 기록 · replay.v1','비교 결과 · report.v1','실행 대기',[
      field('seeds','반복 검증 횟수',[3,5,10],'회')]),
    settings('controller','시스템 제어','운영','ControllerPort','상태·장애 · health.v1','사전 정의된 대응 · action.v1','감시 예시',[
      field('alert_seconds','응답 지연 경고',[10,5,15],'초')]),
    settings('diagnostics','장애 진단','운영','DiagnosticPort','비식별 사건 · incident.v1','원인과 점검 제안 · diagnosis.v1','실행 대기',[
      field('tool','진단 도구',['로컬 규칙','Codex','Claude Code'])]),
    settings('history','기록·모니터링','운영','HistoryPort','판단·체결·상태 이벤트','조회 이력 · replay.v1','예시 데이터',[
      field('refresh_seconds','화면 갱신 간격',[5,10,30],'초')]),
    settings('chat','분석 대화','운영','ChatPort','마스킹한 판단 이력 · replay.v1','근거를 포함한 답변 · answer.v1','예시 문답',[
      model(['로컬 예시','GPT','Claude'])])
  ];
  const get = id => modules.find(m => m.id === id);
  const initial = id => Object.fromEntries(get(id).fields.map(f => [f.key,f.defaultValue]));
  const valid = (id, p) => Boolean(get(id) && p && typeof p === 'object' && !Array.isArray(p) &&
    Object.keys(p).length === get(id).fields.length &&
    get(id).fields.every(f => Object.hasOwn(p, f.key) && f.values.includes(p[f.key])));
  function recipe(id, params, version) {
    if (!valid(id,params) || !Number.isSafeInteger(version) || version<1) throw new Error('잘못된 레시피');
    const data = {module:id,version,...params};
    if (id==='selection') return {...data, model:providers[params.provider].model,contract:'signal.v1'};
    return {...data,contract:get(id).port+'.v1'};
  }
  // Local demonstration only. A checkpoint and its input pipeline are a unit.
  const checkpoints = [
    ['PPO',5,'기술 지표',60,'ppo-5m-60.v1'],
    ['PPO',1,'기술 지표',120,'ppo-1m-120.v1'],
    ['PPO',15,'기술 지표',60,'ppo-15m-60.v1'],
    ['Recurrent PPO',5,'Kronos-small',120,'rppo-5m-120.v1'],
    ['SAC',5,'Kronos-base',60,'sac-5m-60.v1']
  ];
  function checkpoint(trading, features) {
    return checkpoints.find(([m,n,e,k])=>m===trading.model && n===trading.interval_minutes &&
      e===features.encoder && k===features.lookback)?.[4];
  }
  const revision = (id,params,version) => ({version,params:{...params},snapshot:recipe(id,params,version)});
  function initialHistory(id) {
    return [revision(id,initial(id),1)];
  }
  function loadHistory(id, data) {
    if (!Array.isArray(data) || !data.length || data.length>20 ||
        !data.every((x,i)=>x && Number.isSafeInteger(x.version) && x.version>0 && x.version<1e9 &&
          (!i || data[i-1].version+1===x.version) && valid(id,x.params)))
      throw new Error('저장 이력을 검증할 수 없습니다.');
    return data.map(({version,params,snapshot})=>{
      const item=revision(id,params,version);
      if (snapshot!==undefined && JSON.stringify(snapshot)!==JSON.stringify(item.snapshot))
        throw new Error('저장한 레시피와 현재 등록부가 다릅니다.');
      return item;
    });
  }
  function save(id, history, params) {
    const version = history.at(-1).version+1;
    return [...history.slice(-19),revision(id,params,version)];
  }
  function bundle(histories,version) {
    const active=id=>histories[id].at(-1).params;
    const name=checkpoint(active('trading'),active('features'));
    if (!name) throw new Error('등록한 매매 모델과 차트 입력 조합을 선택하세요.');
    if (!Number.isSafeInteger(version) || version<1) throw new Error('배포 버전이 올바르지 않습니다.');
    return {version,checkpoint:name,histories};
  }
  function loadBundle(data) {
    const state=bundle(Object.fromEntries(modules.map(({id})=>[id,loadHistory(id,data.histories[id])])),data.version);
    if (state.checkpoint!==data.checkpoint) throw new Error('저장한 모델 버전이 다릅니다.');
    return state;
  }
  function commit(state,id,drafts,expectedVersion) {
    if (state.version!==expectedVersion) throw new Error('다른 탭에서 변경했습니다. 다시 불러오세요.');
    const histories={...state.histories};
    const ids=['trading','features'].includes(id)?['trading','features']:[id];
    for (const item of ids) {
      const p=drafts[item], old=histories[item];
      if(!valid(item,p)) throw new Error('레시피 범위를 확인하세요.');
      if(get(item).fields.some(f=>old.at(-1).params[f.key]!==p[f.key]))
        histories[item]=save(item,old,p);
    }
    return bundle(histories,state.version+1);
  }

  // The gate cannot originate an order or alter a target. All scores are calibrated
  // directional signals for the same symbol and horizon, not confidence percentages.
  function decide(policy, x) {
    const end = (label,reason,score=null,pass=false) => ({label,reason,score,pass});
    const hold = why => end('판단 보류',why);
    if (!valid('decision',policy)) return hold('레시피 범위를 확인하세요.');
    if (!x || x.paused!==false) return end('주문 차단','신규 주문 허가를 확인할 수 없거나 중지된 상태입니다.');
    if (x.marketReady!==true) return end('주문 차단','시세·계좌 대조가 필요합니다.');
    // withinLimits is the post-action check. An existing overage alone cannot veto a safe reduction.
    if (x.withinLimits!==true) return end('주문 차단','주문 후 위험 한도 검사를 통과하지 못했습니다.');
    if (x.tradingValid!==true) return hold('유효한 매매 제안이 없습니다.');
    if (x.intent==='KEEP') return end('유지','매매 모델이 보유 상태 유지를 제안했습니다.');
    if (x.intent==='REDUCE') return x.held===true
      ? end('축소 심사','보유분 축소는 가중치와 별도로 위험·주문 검사를 거칩니다.',null,true)
      : hold('보유 수량이 없어 매도할 수 없습니다.');
    if (x.intent!=='INCREASE') return hold('유효한 매매 제안이 없습니다.');
    if (x.eligible!==true) return hold('신규 진입 후보가 아닙니다.');
    if (policy.mode==='sequential') return end('제안 통과','후보 여부와 매매 제안을 순서대로 확인했습니다.',null,true);
    // Up to 10 decimal places. Integer products stay below 10^12.
    const scale=1e10;
    const scoreOK = s => Number.isFinite(s) && Math.abs(s)<=1 && Number(s.toFixed(10))===s;
    if (!scoreOK(x.trading) || x.trading<=0) return hold('유효한 매수 방향 제안이 필요합니다.');
    if (policy.selection_pct>0 && (x.selectionValid!==true || !scoreOK(x.selection))) return hold('선정 신호가 만료됐거나 유효하지 않습니다.');
    if (policy.selection_pct>0 && x.aligned!==true) return hold('종목, 판단 기준 시각, 예측 구간 또는 보정 기준이 다릅니다.');
    const pct=policy.selection_pct;
    const sum=pct*(pct?Math.round(x.selection*scale):0)+(100-pct)*Math.round(x.trading*scale);
    const score=sum/(100*scale);
    return sum>=100*Math.round(policy.threshold*scale)
      ? end('제안 통과','목표 비중을 자산 배분과 위험 검사로 전달합니다.',score,true)
      : end('신규 매수 보류','기준 미달입니다. 반대 방향 주문은 만들지 않습니다.',score);
  }
  return {modules,providers,get,initial,valid,recipe,initialHistory,loadHistory,save,decide,
    checkpoints,checkpoint,bundle,loadBundle,commit};
})();
if (typeof module!=='undefined') module.exports=Recipes;
