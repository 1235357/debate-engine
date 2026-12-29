// Run from the repository root. All fetches stay in memory.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const {JSDOM} = require('jsdom');

const html = readFileSync(join(__dirname, '../demo/index.html'), 'utf8');
const ok = data => ({ok: true, json: async () => data});
const sample = (task = 'CODE_REVIEW') => ({
  final_conclusion: '<em>Check the input.</em>', consensus_confidence: .8, partial_return: false,
  critiques_summary: [{role_id: 'A', evidence:'<b>text only</b>', suggested_fix:'raise an error',
    target_area:'negative input', severity:'MAJOR', defect_type:'FACTUAL_ERROR', confidence:.7}],
  debate_metadata: {models_used:['test model'], task_type:task, quorum_achieved:true,
    termination_reason:'COMPLETED', rounds_completed:1, total_cost_usd:.003, total_latency_ms:48}
});
function page(t, path = '') {
  const calls = [], queue = [];
  const dom = new JSDOM(html, {
    url:'https://example.test/debate-engine/' + path, runScripts:'dangerously',
    beforeParse(w) {
      w.fetch = async (url, opt) => {
        calls.push([new URL(url).pathname, opt.body && JSON.parse(opt.body)]);
        return queue.shift()();
      };
    }
  });
  t.after(() => dom.window.close());
  const $ = id => dom.window.document.getElementById(id);
  return {calls, queue, $, doc:dom.window.document, send:() => $('submit-btn').onclick()};
}

test('all four illustrations run locally and distinguish the threshold from comments', t => {
  const {doc, $, calls} = page(t);
  for (const [i, expected] of [['2 / 3','2'],['2 / 3','1'],['1 / 3','1'],['2 / 3','0']].entries()) {
    const button = doc.querySelector('[data-case="'+i+'"]');
    button.click();
    assert.equal(button.getAttribute('aria-pressed'), 'true');
    assert.deepEqual([$('qualify').textContent,$('parsed').textContent],expected);
    const contributors = id => [...$(id).querySelectorAll('.included')].map(cell => cell.textContent).join('');
    assert.equal(contributors('counted-roles'), ['AB','AB','A','AB'][i]);
    assert.equal(contributors('readable-roles'), ['AB','A','A',''][i]);
    assert.equal($('quorum-check').dataset.met, String(i !== 2));
    assert.equal($('parse-check').dataset.met, String(i !== 3));
    assert.equal($('quorum-check').textContent, i === 2 ? 'One reply short' : 'Enough replies');
    assert.equal($('parse-check').textContent, i === 3 ? 'No usable text' : 'Usable text');
    assert.equal($('judge-input').textContent, ['Judge gets two usable reviews','Judge gets one usable review','Judge skipped','Judge skipped'][i]);
  }
  assert.equal(calls.length,0);
});

test('replay links restore only B’s choice without sending or copying the draft', t => {
  const {doc,$,calls} = page(t,'?reply=unreadable#replay');
  assert.equal($('judge-input').textContent,'Judge gets one usable review');
  $('input-content').value = 'leave this on the page';
  doc.querySelector('[data-case="2"]').click();
  assert.equal(doc.location.search,'?reply=timeout');
  assert.equal(doc.location.hash,'#replay');
  assert.equal(doc.defaultView.history.length,1);
  const reloaded = page(t,doc.location.search + doc.location.hash);
  assert.equal(reloaded.$('judge-input').textContent,'Judge skipped');
  assert.notEqual(reloaded.$('input-content').value,$('input-content').value);
  const unknown = page(t,'?reply=other#review');
  assert.equal(unknown.doc.location.hash,'#review');
  assert.equal(unknown.$('judge-input').textContent,'Judge gets two usable reviews');
  assert.equal(calls.length + reloaded.calls.length + unknown.calls.length,0);
});

test('explicit modes preserve the text and agree with the request preview', async t => {
  const {doc,$,calls,queue,send} = page(t);
  const input = '   def f():\n     return 0\n';
  for (const [id,task] of [['code','CODE_REVIEW'],['rag','RAG_VALIDATION'],['arch','ARCHITECTURE_DECISION']]) {
    doc.querySelector('[data-preset="'+id+'"]').click();
    assert.equal($('task-type').value,task);
    $('input-content').value = input;
    $('input-content').oninput();
    assert.ok($('receipt').hidden && $('auto-model').hidden);
    queue.push(() => ok(sample(task)));
    await send();
    const expected = {content:input,task_type:task};
    assert.deepEqual(calls.at(-1), ['/api/quick-critique',expected]);
    assert.equal($('payload').textContent,'POST /api/quick-critique\n'+JSON.stringify(expected,null,2));
    assert.equal($('report-title').textContent,'Review summary');
    assert.equal($('metric-agents').textContent,'1');
    assert.equal($('metric-confidence').textContent,'80%');
    assert.equal($('chat-messages').querySelector('em,b'),null);
    assert.match($('chat-messages').textContent,/<b>text only/);
  }
});

test('only automatic review sends a model, one request at a time', async t => {
  const {calls,queue,$,send} = page(t);
  $('task-type').value = 'AUTO';
  $('task-type').onchange();
  assert.equal($('auto-model').hidden,false);
  let done;
  queue.push(() => new Promise(resolve => { done = resolve; }));
  const first = send();
  await send();
  assert.equal(calls.length,1);
  assert.ok($('input-content').disabled && $('submit-btn').disabled);
  assert.deepEqual(calls[0],['/api/chat',{messages:[{role:'user',content:$('input-content').value}], model:$('model-select').value}]);
  done(ok(sample('GENERAL_CRITIQUE')));
  await first;
  assert.match($('chat-messages').textContent,/GENERAL_CRITIQUE/);
  $('model-select').onchange();
  assert.ok($('receipt').hidden && !$('submit-btn').disabled);
});

test('failed reruns never show old metrics or a stale verdict, and a retry works', async t => {
  const {queue,$,send} = page(t);
  const original = $('input-content').value;
  for (const fail of [() => ({ok:false,status:503}), () => {throw Error('offline');},
    () => ({ok:true,json:async()=>JSON.parse('{')}),
    () => ok(sample('RAG_VALIDATION')), () => ok({...sample(),consensus_confidence:null}),
    () => ok({...sample(),critiques_summary:[null]})]) {
    queue.push(() => ok(sample()),fail);
    await send();
    assert.equal($('metric-time').textContent,'48 ms');
    await send();
    assert.ok($('receipt').hidden);
    for (const id of ['metric-agents','metric-time','metric-confidence','metric-cost','report-title','chat-messages']) {
      assert.equal($(id).textContent,'');
    }
    assert.equal($('status-message').dataset.kind,'error');
    assert.equal($('input-content').value,original);
    assert.equal($('submit-btn').disabled,false);
  }
});

test('a stop with no comments can also have partial_return false', async t => {
  const {queue,$,send} = page(t);
  for (const partial of [true,false]) {
    const data = sample();
    data.partial_return = partial;
    if (!partial) data.critiques_summary = [];
    Object.assign(data.debate_metadata,{quorum_achieved:false,termination_reason: partial?'QUORUM_FAILED':'COST_BUDGET_EXCEEDED'});
    queue.push(() => ok(data));
    await send();
    assert.equal($('metric-confidence').textContent,'—');
    assert.equal($('report-title').textContent,partial?'Partial review':'No readable comments');
    assert.ok($('chat-messages').textContent.includes(data.debate_metadata.termination_reason));
  }
});

test('a late health response cannot replace a review error', async t => {
  const {queue,$,send} = page(t);
  let done;
  queue.push(() => new Promise(resolve => { done = resolve; }), () => ({ok:false,status:503}));
  const check = $('check-connection').onclick();
  await send();
  done(ok({status:'ok'}));
  await check;
  assert.match($('heartbeat-status').textContent,/reachable/);
  assert.match($('status-message').textContent,/unavailable/);
});

test('a failed judge can return a false flag even after the minimum was met', async t => {
  const {queue,$,send} = page(t);
  const data = sample();
  data.partial_return = true;
  Object.assign(data.debate_metadata,{quorum_achieved:false,termination_reason:'JUDGE_FAILED'});
  queue.push(() => ok(data));
  await send();
  assert.match($('chat-messages').textContent,/judge failed after the calls qualified/);
  assert.equal($('metric-confidence').textContent,'—');
});

test('a second parse failure removes the last readable opinion without changing the call count', t => {
  const {doc,$,calls} = page(t,'?reply=neither#replay');
  assert.equal($('qualify').textContent,'2 / 3');
  assert.equal($('parsed').textContent,'0');
  assert.equal($('a-title').textContent,'Unreadable reply');
  assert.equal($('judge-input').textContent,'Judge skipped');
  doc.querySelector('[data-case="1"]').click();
  assert.equal($('a-title').textContent,'Raise an exception.');
  assert.equal($('qualify').textContent,'2 / 3');
  assert.equal($('parsed').textContent,'1');
  assert.equal($('judge-input').textContent,'Judge gets one usable review');
  assert.equal(calls.length,0);
});

test('the result reports observed counts and rejects conflicting review data', async t => {
  const {queue,$,send} = page(t);
  const data = sample();
  Object.assign(data.debate_metadata,{qualifying_reviews:2,readable_critiques:1});
  queue.push(() => ok(data));
  await send();
  assert.match($('chat-messages').textContent,/Calls counted · 2\/3\s+\/\s+Readable reviews · 1/);
  for (const [n,readable] of [[1,1],[2,2],['2',1],[4,1],[2,null],[null,1]]) {
    Object.assign(data.debate_metadata,{qualifying_reviews:n,readable_critiques:readable});
    queue.push(() => ok(data));
    await send();
    assert.ok($('receipt').hidden);
    assert.equal($('chat-messages').textContent,'');
  }
  data.critiques_summary = [];
  Object.assign(data.debate_metadata,{qualifying_reviews:2,readable_critiques:0,termination_reason:'NO_READABLE_CRITIQUES',quorum_achieved:false});
  queue.push(() => ok(data));
  await send();
  assert.equal($('report-title').textContent,'No readable comments');
  assert.equal($('metric-confidence').textContent,'—');
});
