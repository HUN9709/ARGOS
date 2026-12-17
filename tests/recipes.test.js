'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const R = require('../recipes.js');

const policy = {...R.initial('decision'),mode:'weighted'};
const valid = {
  paused:false, marketReady:true, withinLimits:true, eligible:true, held:true,
  aligned:true, tradingValid:true, selectionValid:true, intent:'INCREASE',
  selection:-0.8, trading:0.6
};
const run = (input = {}, settings = {}) => R.decide({...policy,...settings},{...valid,...input});

test('All module defaults produce distinct, serializable recipes', () => {
  assert.equal(new Set(R.modules.map(m=>m.id)).size, 17);
  assert.equal(new Set(R.modules.map(m=>m.port)).size, 17);
  for (const m of R.modules) {
    assert.ok(m.input && m.output);
    const data = R.recipe(m.id,R.initial(m.id),1);
    assert.deepEqual(JSON.parse(JSON.stringify(data)),data);
  }
});

test('The two selection exports match the Python fixtures', () => {
  const first = R.initial('selection');
  assert.deepEqual(R.recipe('selection',first,1),require('../examples/selection/recipe.json'));
  assert.deepEqual(R.recipe('selection',{...first,provider:'anthropic'},2),require('../examples/selection/recipe-claude.json'));
});

test('Unregistered providers, extra fields and invalid revisions are rejected', () => {
  for(const extra of [{provider:'unknown'},{api_key:'fake'},{ttl_seconds:'300'}]) {
    const params = {...R.initial('selection'),...extra};
    assert.throws(()=>R.recipe('selection',params,1));
    assert.throws(()=>R.loadHistory('selection',[{version:2,params}]));
  }
  assert.throws(()=>R.recipe('decision',policy,-1));
  assert.equal(run({},{selection_pct:101}).pass,false);
});

test('Rollback creates a new version and retention is bounded', () => {
  let history = R.initialHistory('decision');
  const update = {...policy,selection_pct:20};
  history = R.save('decision',history,update);
  update.selection_pct = 10;
  history = R.save('decision',history,history[0].params);
  assert.deepEqual(history.map(h=>h.params.selection_pct),[30,20,30]);
  for (let i=0;i<20;i++) history=R.save('decision',history,{...policy,selection_pct:i});
  assert.equal(history.length,20);
  assert.equal(history[0].version,4);
  assert.deepEqual(R.loadHistory('decision',history),history);
});

test('Weight affects only the entry gate, including at threshold equality', () => {
  assert.equal(run().score,0.18);
  assert.equal(run().pass,false);
  assert.equal(run({},{selection_pct:20}).score,0.32);
  assert.equal(run({},{selection_pct:20}).pass,true);
  assert.equal(run({selection:-0.2},{selection_pct:50}).pass,true);
  assert.equal(run({selection:-1},{selection_pct:100}).pass,false);
});

test('Fresh profiles use sequential gating and never switch to weighted implicitly', () => {
  assert.equal(R.initial('decision').mode,'sequential');
  assert.equal(R.decide(R.initial('decision'),valid).pass,true);
  assert.equal(R.decide(policy,valid).pass,false);
});

test('Fixed-point comparisons never round an undershoot up to the threshold', () => {
  for(const trading of [0.199999999,0.1999999999,0.19999999999]) {
    assert.equal(run({trading},{selection_pct:0}).pass,false);
  }
  assert.equal(run({trading:0.2},{selection_pct:0}).pass,true);
  assert.equal(run({selection:-0.2,trading:0.6},{selection_pct:50}).pass,true);
});

test('A stale tab cannot overwrite the first commit and snapshots cannot drift', () => {
  const initial=R.bundle(Object.fromEntries(R.modules.map(m=>[m.id,R.initialHistory(m.id)])),1);
  const drafts={selection:{provider:'anthropic',ttl_seconds:60}};
  const saved=R.commit(initial,'selection',drafts,1);
  assert.throws(()=>R.commit(saved,'selection',drafts,1));
  assert.deepEqual(R.loadBundle(JSON.parse(JSON.stringify(saved))),saved);
  saved.histories.selection.at(-1).snapshot.model='unknown';
  assert.throws(()=>R.loadBundle(saved));
});

test('An incompatible pipeline cannot partially update the active checkpoint', () => {
  const initial=R.bundle(Object.fromEntries(R.modules.map(m=>[m.id,R.initialHistory(m.id)])),1);
  const drafts={trading:{model:'PPO',interval_minutes:1},features:R.initial('features')};
  assert.throws(()=>R.commit(initial,'features',drafts,1));
  assert.equal(initial.histories.trading.length,1);
  assert.equal(initial.histories.features.length,1);
  drafts.features.lookback=120;
  const next=R.commit(initial,'trading',drafts,1);
  assert.equal(next.checkpoint,'ppo-1m-120.v1');
  assert.equal(next.histories.features.at(-1).version,2);
  assert.equal(next.histories.trading.at(-1).version,2);
  assert.equal(initial.checkpoint,'ppo-5m-60.v1');
});

test('No entry from missing or mismatched scores, but neutral scores are usable', () => {
  assert.equal(run({selection:0}).pass,true);
  for (const patch of [{selection:null},{selectionValid:false},{aligned:false},{trading:NaN},
    {trading:0},{trading:1.01},{tradingValid:false},{eligible:false}]) {
    assert.equal(run(patch).pass,false);
  }
  assert.equal(run({selection:null,selectionValid:false},{selection_pct:0}).pass,true);
  assert.equal(run({tradingValid:false,selection:1},{selection_pct:100}).pass,false);
});

test('Sequential mode needs a valid proposal and eligibility, scores are optional', () => {
  const seq = {mode:'sequential'};
  const input = {selection:null,selectionValid:false,trading:null};
  assert.equal(run(input,seq).pass,true);
  assert.equal(run(input,seq).score,null);
  assert.equal(run({...input,eligible:false},seq).pass,false);
  assert.equal(run({...input,tradingValid:false},seq).pass,false);
});

test('Selection cannot turn KEEP into a buy or block a valid reduction', () => {
  assert.equal(run({intent:'KEEP',selection:1}).pass,false);
  const reduce = {intent:'REDUCE',eligible:false,selectionValid:false};
  assert.equal(run(reduce).pass,true);
  assert.equal(run({...reduce,held:false}).pass,false);
  assert.equal(run({...reduce,tradingValid:false}).pass,false);
});

test('Missing safety state, a halt, stale prices and limits always block', () => {
  for (const mode of ['sequential','weighted']) {
    for (const intent of ['REDUCE','INCREASE']) {
      for (const patch of [{paused:true},{paused:undefined},{marketReady:false},{withinLimits:false},{withinLimits:'true'}]) {
        const result=run({intent,selection:1,...patch},{mode,selection_pct:100});
        assert.equal(result.pass,false);
        assert.equal(result.score,null);
      }
    }
  }
});
