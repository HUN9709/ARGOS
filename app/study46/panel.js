'use strict';

// This panel has its own revision and registration, independent of the studio model selection.
(() => {
  const strategies = {hold:'단순 보유', rule:'고정 규칙', trade_q:'매매 Q', risk_q:'위험 Q'};
  const policies = {liquidate:'당일 청산', carry:'익일 이월'};
  const limits = {
    capacity:[1,6], latency_ms:[0,60000], impact_bps:[0,100],
    min_trades:[1,1000], min_days:[1,1000], min_edge_bps:[0,1000]
  };
  const id = v => typeof v === 'string' && /^[0-9a-f]{32}$/.test(v);
  const count = v => Number.isSafeInteger(v) && v >= 0;
  const measure = v => v === null || Number.isFinite(v);
  const validConfig = c => typeof c?.policy === 'string' && Object.hasOwn(policies,c.policy)
    && Object.entries(limits).every(([key,[low,high]]) =>
      Number.isSafeInteger(c[key]) && c[key] >= low && c[key] <= high);
  const baseRow = row => typeof row?.strategy === 'string' && Object.hasOwn(strategies,row.strategy)
    && Number.isSafeInteger(row.seed);

  function goodReport(r) {
    return id(r?.run_id) && r.external_requests === 0 && r.promoted === false
      && typeof r.decision === 'string' && typeof r.reason === 'string'
      && ['observations','selected','controls','missing'].every(k => count(r.cohort?.[k]))
      && count(r.metrics?.days) && measure(r.metrics.median_edge_bps) && measure(r.metrics.interaction_bps)
      && Array.isArray(r.metrics.zero_trade_seeds) && r.metrics.zero_trade_seeds.every(Number.isSafeInteger)
      && Array.isArray(r.ledger) && r.ledger.every(row => baseRow(row) && count(row.buys)
        && count(row.sells) && count(row.open_qty) && Number.isFinite(row.pnl) && Number.isFinite(row.fees)
        && Number.isFinite(row.gap) && (typeof row.failed_close === 'boolean' || count(row.failed_close)))
      && Array.isArray(r.comparison) && r.comparison.every(row => baseRow(row)
        && [0,1,2].includes(row.cost_multiplier) && ['fixed','retrained'].includes(row.mode)
        && count(row.fills) && Number.isFinite(row.profit) && measure(row.exposure_pct));
  }
  function safe(s) {
    return s?.order_enabled === false && count(s.revision) && typeof s.busy === 'boolean'
      && typeof s.error === 'string' && count(s.progress) && s.progress <= 100 && typeof s.message === 'string'
      && (s.registration === null || (id(s.registration?.id) && validConfig(s.registration.config)))
      && (s.report === null || goodReport(s.report));
  }
  if (typeof module !== 'undefined') {
    module.exports = {safe,goodReport,validConfig};
    return;
  }
  const field = name => get('study46-'+name);
  if (!field('panel')) return;
  if (token === 'offline' || location.protocol === 'file:') {
    field('status').textContent = '앱 연결 필요';
    field('hint').textContent = 'ARGOS 앱에서 전략 검증을 실행하세요.';
    return;
  }

  let current = null, waiting = false, timer = 0, edited = false;
  const keys = ['policy',...Object.keys(limits)];
  const num = v => Number.isFinite(v) ? v.toLocaleString('ko-KR',{maximumFractionDigits:4}) : '—';
  const bps = v => Number.isFinite(v) ? num(v)+'bp' : '산출 불가';
  const draft = () => Object.fromEntries(keys.map(k => [k, k === 'policy' ? field(k).value : field(k).valueAsNumber]));
  const matches = c => keys.every(k => current?.registration?.config[k] === c[k]);

  function controls() {
    const config = draft(), busy = current?.busy, blocked = !current || busy || waiting || finished;
    field('refresh').disabled = waiting || finished;
    field('fields').disabled = blocked;
    field('register').disabled = blocked || !validConfig(config);
    field('run').disabled = blocked || !matches(config);
    field('cancel').disabled = !busy || waiting || finished;
    field('export').disabled = blocked || !current?.report;
    field('hint').textContent = !current || busy ? ''
      : !validConfig(config) ? '구독 한도 1~6종목, 지연 0~60,000ms, 충격 0~100bp, 최소 거래 수와 거래일 수 1~1,000, 개선폭 0~1,000bp 범위에서 정수를 입력하세요.'
      : !current.registration ? '조건을 등록하면 검증을 실행할 수 있습니다.'
      : !matches(config) ? '입력값이 등록한 조건과 다릅니다. 변경한 조건을 등록한 뒤 실행하세요.' : '';
  }
  function cards(name, entries) {
    field(name).replaceChildren(...entries.map(([label,value]) => {
      const cell = element('div','');
      cell.append(element('dt',label),element('dd',value));
      return cell;
    }));
  }
  function table(name, rows, values) {
    if (!rows.length) {
      const tr = element('tr','');
      const td = element('td','이 조건에서 확인할 기록이 없습니다.','placeholder');
      td.colSpan = name === 'ledger' ? 9 : 7;
      tr.append(td);
      field(name).replaceChildren(tr);
      return;
    }
    field(name).replaceChildren(...rows.map(row => {
      const tr = element('tr','');
      for (const value of [strategies[row.strategy],row.seed,...values(row)]) tr.append(element('td',value));
      return tr;
    }));
  }
  function report(r) {
    const m = r.metrics, c = r.cohort;
    field('version').textContent = '실행 ID '+r.run_id+' · 외부 요청 '+num(r.external_requests)+'건 · 운영 승격 없음';
    field('decision').textContent = r.decision;
    field('reason').textContent = r.reason;
    cards('metrics',[
      ['평가 거래일',num(m.days)+'일'], ['개선폭 중앙값',bps(m.median_edge_bps)],
      ['결합 효과',bps(m.interaction_bps)], ['무거래 시드',m.zero_trade_seeds.join(', ') || '없음']
    ]);
    cards('cohort',[
      ['관측',num(c.observations)], ['선정',num(c.selected)], ['대조',num(c.controls)], ['결측',num(c.missing)]
    ]);
    table('ledger',r.ledger,row => [
      num(row.buys),num(row.sells),num(row.open_qty),num(row.pnl),num(row.fees),num(row.gap),
      typeof row.failed_close === 'boolean' ? (row.failed_close ? '예' : '아니요') : num(row.failed_close)+'건'
    ]);
    table('comparison',r.comparison,row => [
      row.mode === 'fixed' ? '체결 고정' : '재학습', row.cost_multiplier+'배',
      num(row.fills),num(row.profit),num(row.exposure_pct)
    ]);
  }
  function draw(s) {
    const registration = s.registration;
    field('frozen').hidden = !registration;
    if (registration) {
      const c = registration.config;
      if (!edited) for (const k of keys) field(k).value = c[k];
      field('registration').textContent = '등록 ID '+registration.id;
      field('config').textContent = [
        policies[c.policy], '구독 '+c.capacity+'종목', '지연 '+num(c.latency_ms)+'ms', '충격 '+bps(c.impact_bps),
        '최소 '+num(c.min_trades)+'건', '최소 '+num(c.min_days)+'일', '최소 개선폭 '+bps(c.min_edge_bps)
      ].join(' · ');
    }
    field('progress').hidden = !s.busy;
    field('progress').value = s.progress;
    field('message').textContent = (s.busy ? s.progress+'% ' : '')+s.message;
    field('error').textContent = s.error;
    field('status').textContent = s.busy ? '검증 중 '+s.progress+'%' : s.error ? '오류 확인'
      : s.report?.decision || (registration ? '등록 완료' : '사전 등록');
    field('report').hidden = !s.report || s.busy;
    if (!field('report').hidden) report(s.report);
  }

  const options = () => ({
    headers:{'X-Argos-Session':token}, cache:'no-store', redirect:'error', signal:AbortSignal.timeout(15000)
  });
  async function request(action, data = {}) {
    if (finished || waiting || (action && !current)) return;
    clearTimeout(timer);
    waiting = true;
    controls();
    try {
      const opts = options();
      if (action) {
        opts.method = 'POST';
        opts.headers['Content-Type'] = 'application/json';
        opts.body = JSON.stringify({action,revision:current.revision,...data});
      }
      const response = await fetch('/study46',opts);
      const s = await response.json();
      if (!response.ok || !safe(s)) {
        const reason = typeof s?.error === 'string' && s.error || '검증 상태를 확인할 수 없습니다.';
        throw new Error(reason+' 검증 상태를 새로고침하세요.');
      }
      current = s;
      if (action === 'register' && !s.error) edited = false;
      draw(s);
    } catch (error) {
      current = null;
      field('status').textContent = '상태 확인 필요';
      for (const key of ['frozen','progress','report']) field(key).hidden = true;
      field('message').textContent = '';
      field('error').textContent = error.name === 'Error' ? error.message
        : '응답을 확인하지 못했습니다. 요청을 다시 보내지 않았습니다. 검증 상태를 새로고침하세요.';
    } finally {
      waiting = false;
      controls();
      if (current?.busy) timer = setTimeout(request,500);
    }
  }
  field('fields').addEventListener('input',() => { edited = true; controls(); });
  field('register').onclick = () => {
    const config = draft();
    if (!current?.busy && validConfig(config)) request('register',{config});
  };
  field('run').onclick = () => {
    if (current?.registration && !current.busy && matches(draft()))
      request('run',{registration_id:current.registration.id});
  };
  field('cancel').onclick = () => { if (current?.busy) request('cancel'); };
  field('refresh').onclick = () => request();
  get('show-studio').addEventListener('click',() => request());
  get('rl-refresh').addEventListener('click',() => request());
  field('panel').addEventListener('toggle',() => { if (field('panel').open) request(); });
  field('export').onclick = async () => {
    const rid = current?.report?.run_id;
    if (!id(rid) || current.busy || waiting || finished) return;
    waiting = true;
    controls();
    try {
      const res = await fetch('/study46/export?run_id='+rid,options());
      if (!res.ok) throw Error();
      // Keep float and integer representations intact for the Python replay digest.
      const raw = await res.text();
      const archive = JSON.parse(raw), r = archive.report ?? archive;
      if (!goodReport(r) || r.run_id !== rid || current.report?.run_id !== rid || finished
          || ('order_enabled' in archive && archive.order_enabled !== false)) throw Error();
      const link = element('a','');
      link.href = URL.createObjectURL(new Blob([raw],{type:'application/json'}));
      link.download = 'argos-study46-'+rid+'.json';
      link.click();
      setTimeout(() => URL.revokeObjectURL(link.href),3000);
      field('error').textContent = current.error;
    } catch {
      field('error').textContent = '실행 기록을 대조할 수 없습니다. 검증 상태를 새로고침한 뒤 다시 저장하세요.';
    } finally {
      waiting = false;
      controls();
    }
  };
})();
