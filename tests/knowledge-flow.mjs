// Run with node --experimental-strip-types --test tests/knowledge-flow.mjs
// The sibling Platform and ISLAND checkouts are required. All names and data are synthetic.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { randomUUID } from 'node:crypto';
import { spawn } from 'node:child_process';
import { createInterface } from 'node:readline';
import { freshDb, as, rows, USER, ORG } from '../../Platform/tests/db/harness.mjs';
import { CoreLibraryApi } from '../../ISLAND/js/library.js';

const key = randomUUID();
let handler;
globalThis.Deno = {
  serve(fn) { handler = fn; },
  env: { get: k => ({ KNOWLEDGE_SYNC_SECRET: key, SUPABASE_URL: 'https://local.invalid',
    SUPABASE_SERVICE_ROLE_KEY: 'fake' })[k] },
};
await import('../../Platform/supabase/functions/knowledge-sync/index.ts');

test('employee feedback → department drafting → independent review → ERP and host → withdrawal', {timeout: 180000}, async t => {
  const db = await freshDb();
  t.after(() => db.close());
  // PostgREST adapter: use named arguments, real grants, RLS and migrations.
  const invoke = async (who, name, args = {}) => {
    assert.match(name, /^(knowledge_(center|submit_scoped|lookup|review|source|request|basis|retire|snapshot|download)|library_(publish|search|documents))$/);
    const params = Object.keys(args).map((p, i) => {
      assert.match(p, /^p_[a-z_]+$/);
      return p + ' => $' + (i + 1);
    });
    const call = 'island_api.' + name + '(' + params.join(',') + ')';
    const table = ['knowledge_lookup', 'library_search', 'library_documents'].includes(name);
    const data = await as(db, who, d => rows(d, table ? 'select * from ' + call : 'select ' + call + ' as value', Object.values(args)));
    return table ? data : data[0].value;
  };
  const client = who => new CoreLibraryApi({schema: schema => ({
    rpc: async (name, args) => {
      assert.equal(schema, 'island_api');
      return {data: await invoke(who, name, args)};
    },
  })}, {library: {live: true}});
  const employee = client(USER.cgA), editor = client(USER.homecareHead), reviewer = client(USER.ceo), reader = client(USER.cgB);
  const prior = globalThis.fetch;
  t.after(() => { globalThis.fetch = prior; });
  globalThis.fetch = async (url, init) => {
    assert.equal(init.headers['Content-Profile'], 'island_api');
    return Response.json(await invoke('service', url.split('/').pop(), JSON.parse(init.body)));
  };

  // Real worker, HMAC and migrations. Model indexing uses a synthetic manifest.
  const proc = spawn('python3', ['-B', '-u', 'tests/flow_host.py'], {
    cwd: new URL('../', import.meta.url), env: {PATH: process.env.PATH, KNOWLEDGE_SYNC_SECRET: key},
    stdio: ['pipe', 'pipe', 'inherit'],
  });
  t.after(() => proc.kill());
  const lines = createInterface({input: proc.stdout})[Symbol.asyncIterator]();
  const refresh = async () => {
    proc.stdin.write('refresh\n');
    while (true) {
      const line = await lines.next();
      assert.equal(line.done, false, 'worker stopped');
      const msg = JSON.parse(line.value);
      if (msg.docs) return msg.docs;
      const result = await handler(new Request('https://local.invalid/knowledge-sync', {
        method: 'POST', headers: msg.headers, body: msg.body,
      }));
      assert.equal(result.status, 200);
      proc.stdin.write(await result.text() + '\n');
    }
  };

  const unit = ORG.homecare, title = '會議室借用流程';
  const {id:request} = await employee.requestKnowledge({unit, kind:'question',body:'員工回饋專屬測試文字，會議室如何預約？'});
  assert.equal((await employee.knowledgeCenter()).edit_units.length,0);
  assert.equal((await editor.knowledgeCenter()).requests[0].id, request);
  const basis = {unit,kind:'policy',title:'場地使用示例辦法',version:'V1',locator:'第二條',
    excerpt:'會議室使用前須至一樓櫃檯登記。',reference:'示例文件 GA-001',effective:'2021-01-01'};
  await assert.rejects(employee.registerBasis(basis),{code:'42501'});
  const {id:source} = await reviewer.registerBasis(basis);
  const {id:secondary} = await reviewer.registerBasis({...basis,kind:'culture',title:'合成空間使用守則',
    excerpt:'使用共用空間前請確認預約登記。'});
  const draft = {unit,title,sources:[source,secondary],metadata:{kind:'sop',topic:'會議室'},request,body:'## 如何預約會議室？\n請到一樓櫃檯登記。'};
  await assert.rejects(employee.submitKnowledge(draft),{code:'42501'});
  const {id} = await editor.submitKnowledge(draft);
  assert.equal((await reviewer.knowledgeCenter()).reviews[0].source.id,source);
  assert.deepEqual((await reviewer.knowledgeCenter()).reviews[0].sources.map(s=>s.id),[source,secondary]);
  await assert.rejects(editor.reviewKnowledge(id,true,''),{code:'42501'});
  assert.deepEqual(await reader.shelves(),[]);
  assert.deepEqual(await refresh(),[]);
  await reviewer.reviewKnowledge(id,true,'核准');
  const answer = JSON.stringify(await reader.ask('預約會議室'));
  assert.match(answer,/一樓櫃檯/);
  assert.match(answer,/場地使用示例辦法/);
  const corpus = await refresh();
  assert.equal(corpus.length,1);
  assert.equal(corpus[0].revision,id);
  assert.equal(corpus[0].basis,source);
  assert.match(corpus[0].citation,/第二條/);
  assert.match(corpus[0].citation,/合成空間使用守則/);
  assert.match(corpus[0].markdown,/適用資訊｜作業流程 · 會議室/);
  assert.equal((await reader.downloadKnowledge(corpus[0].id)).markdown,corpus[0].markdown);
  assert.doesNotMatch(JSON.stringify(corpus),/員工回饋專屬測試文字/);
  const doc = (await reader.shelves())[0];
  const original = await editor.knowledgeSource(doc.id);
  await reviewer.retireBasis(secondary); // one withdrawn supporting citation removes the entire document
  assert.deepEqual(await reader.shelves(),[]);
  assert.doesNotMatch(JSON.stringify(await reader.ask('預約會議室')),/一樓櫃檯/);
  assert.deepEqual(await refresh(),[]);
  await assert.rejects(reader.document(doc.id));
  const {id:next} = await reviewer.registerBasis({...basis,version:'V2',excerpt:'會議室使用前須至二樓辦公室登記。'});
  const {id:change} = await editor.submitKnowledge({unit,document:doc.id,baseSha:original.sha256,title,
    source:next,body:'## 如何預約會議室？\n請到二樓辦公室登記。'});
  assert.deepEqual(await refresh(),[]);
  await reviewer.reviewKnowledge(change,true,'核准');
  const updated = await refresh();
  assert.equal(updated.length,1);
  assert.equal(updated[0].id,doc.id);
  assert.equal(updated[0].basis,next);
  assert.match(updated[0].markdown,/二樓辦公室/);
  assert.doesNotMatch(updated[0].markdown,/一樓櫃檯/);
  // All three types must remain separate, and unreviewed requests must never be indexed.
  for (const kind of ['law','culture']) {
    const {id:source} = await reviewer.registerBasis({...basis,kind,title:'合成示例'+kind,
      reference:'https://example.invalid/fixture',excerpt:'受理服務前先確認所需資料。'});
    const {id:submission} = await editor.submitKnowledge({unit,source,title:'服務受理'+kind,
      body:'受理服務應確認資料。'});
    await reviewer.reviewKnowledge(submission,true,'核准');
  }
  const all = await refresh();
  assert.deepEqual(all.map(d => d.kind).sort(), ['culture','law','policy']);
  await assert.rejects(invoke(USER.cgA,'knowledge_snapshot',{p_nonce: randomUUID()}),{code:'42501'});
  const nonce = randomUUID();
  await invoke('service','knowledge_snapshot',{p_nonce: nonce});
  await assert.rejects(invoke('service','knowledge_snapshot',{p_nonce: nonce}),{code:'23505'});
});
