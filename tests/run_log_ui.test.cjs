const {test} = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const script = fs.readFileSync(process.env.OVERTIME_LOG_UI_SCRIPT, 'utf8');
const flush = () => new Promise(resolve => setImmediate(resolve));

function browser(fetch) {
  class Element {
    constructor() { this.options = []; this.index = -1; this.messages = []; this.style = {}; }
    get value() { return this.options[this.index]?.value || ''; }
    set value(value) { this.index = this.options.findIndex(o => o.value === value); }
    replaceChildren() { this.options = []; this.index = -1; }
    add(option) { this.options.push(option); if (this.index < 0) this.index = 0; }
    appendChild(node) { this.messages.push(node.textContent); }
    set innerHTML(value) { this.messages = []; }
  }
  const elements = new Map();
  const element = id => {
    if (!elements.has(id)) elements.set(id, new Element());
    return elements.get(id);
  };
  const streams = [];
  const context = vm.createContext({
    document: {getElementById: element, addEventListener() {}, createElement: () => new Element()},
    Option: class { constructor(text, value) { this.text = text; this.value = value; } },
    fetch, URL, setTimeout,
    EventSource: class { constructor(url) { this.url = url; streams.push(this); } close() { this.closed = true; } },
  });
  vm.runInContext(script, context);
  vm.runInContext('tickets = [{key:"OWL-12"},{key:"OWL-16"}]; selected.add("OWL-16");', context);
  return {context, element, streams};
}

const ids = {a:'11111111-1111-4111-8111-111111111111', b:'22222222-2222-4222-8222-222222222222'};
const runs = [{key:'OWL-12',run_id:ids.a,status:'fail'}, {key:'OWL-16',run_id:ids.b,status:'pass'}];
const response = body => ({ok:true,json:async()=>body});

test('ticket log selection does not select work or start a job, and survives refresh', async () => {
  const requests = [];
  const b = browser(async path => {
    requests.push(path);
    return response(path === '/api/runs' ? runs : {logs:['only OWL-12 output'],cursor:20,log_eof:true,status:'fail'});
  });
  await b.context.viewTicketLogs('OWL-12'); await flush();
  assert.equal(b.element('log-ticket').value, 'OWL-12');
  assert.equal(b.element('log-run').value, ids.a);
  assert.deepEqual(b.element('log-body').messages, ['only OWL-12 output']);
  assert.deepEqual(Array.from(vm.runInContext('[...selected]', b.context)), ['OWL-16']);
  await b.context.refreshLogRuns();
  assert.equal(b.element('log-run').value, ids.a);
  assert.ok(requests.every(path => !path.includes('/api/start')));
});

test('late response from a previously selected ticket cannot contaminate current logs', async () => {
  let completeFirst;
  const b = browser(async path => {
    if (path === '/api/runs') return response(runs);
    if (path.includes('OWL-12')) return new Promise(resolve => { completeFirst = resolve; });
    return response({logs:['OWL-16 current'],cursor:10,log_eof:true,status:'pass'});
  });
  await b.context.viewTicketLogs('OWL-12');
  await b.context.viewTicketLogs('OWL-16'); await flush();
  completeFirst(response({logs:['OWL-12 stale'],cursor:10,log_eof:true,status:'fail'})); await flush();
  assert.deepEqual(b.element('log-body').messages, ['OWL-16 current']);
});

test('a ticket with no execution history shows an empty state instead of system refresh lines', async () => {
  const paths = [];
  const b = browser(async path => {
    paths.push(path);
    return response(path === '/api/runs' ? [] : {logs:[],cursor:0,log_eof:true,status:'legacy'});
  });
  await b.context.viewTicketLogs('OWL-12'); await flush();
  assert.equal(b.element('log-run').value, 'legacy');
  assert.ok(b.element('log-body').messages[0].includes('이 티켓의 이전 로그가 없습니다'));
  assert.equal(b.streams.length,0);
  assert.ok(paths.some(path => path.startsWith('/api/ticket-logs/OWL-12')));
});

test('replay advances cursor without duplicates and keeps system logs behind explicit selection', async () => {
  const cursors = [];
  const b = browser(async path => {
    if (path === '/api/runs') return response(runs);
    const cursor = Number(new URL('https://example.test'+path).searchParams.get('cursor'));
    cursors.push(cursor);
    return response(cursor === 0 ? {logs:['first'],cursor:10,log_eof:false,status:'pass'} : {logs:['second'],cursor:20,log_eof:true,status:'pass'});
  });
  await b.context.viewTicketLogs('OWL-12'); await flush();
  assert.deepEqual(cursors, [0,10]);
  assert.deepEqual(b.element('log-body').messages, ['first','second']);
  assert.equal(b.streams.length,0);
  b.element('log-ticket').value = '__system__'; b.context.changeLogTicket();
  assert.equal(b.streams.length,1);
  assert.ok(b.streams[0].url.startsWith('/api/logs?scope=system&since='));
  await b.context.viewTicketLogs('OWL-16'); await flush();
  assert.equal(b.streams[0].closed,true);
});
