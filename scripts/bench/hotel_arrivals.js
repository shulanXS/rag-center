import http from 'k6/http';
import exec from 'k6/execution';
import {Counter, Trend} from 'k6/metrics';

const started = new Counter('cases_started');
const completed = new Counter('cases_completed');
const errors = new Counter('case_errors');
const first = new Trend('first_guidance_ms', true);
const final = new Trend('complete_guidance_ms', true);
const received = new Trend('accept_ms', true);
const rejected = new Counter('rejected');
const timedOut = new Counter('timeouts');
const api = 'http://127.0.0.1:18765';
export const options = {
  scenarios: {employee: {executor:'constant-arrival-rate', rate:Number(__ENV.RATE), timeUnit:'1s',
    duration:__ENV.SECONDS+'s', preAllocatedVUs:8, maxVUs:32, gracefulStop:'30s'}},
  summaryTrendStats:['med','p(95)','max','count'], systemTags:['method','name','status']
};
const bookingCases = [
  {turns: [{question: 'The conference rate is $320 per night including tax, below Navan. Can I book?', action: 'ap_exception'}]},
  {turns: [
    {question: 'The conference block costs less than Navan. Can I book?', action: 'ask_rate'},
    {question: '$320 per night including tax. It is cheaper than Navan.', action: 'ap_exception'}
  ]},
  {turns: [{question: 'Who approves an ordinary hotel outside Navan?', action: 'outside_approval'}]}
];
const cases = __ENV.HOTEL_WORKLOAD === 'quote-updates'
  ? JSON.parse(open('../../eval/fixtures/hotel_quote_updates_en.json'))
  : bookingCases;

function turn(question, parent, key) {
  const headers = {'Content-Type':'application/json', Origin:api, Cookie:'policy_session='+__ENV.HOTEL_SESSION, 'Idempotency-Key':key};
  const begin = Date.now();
  const res = http.post(api+'/api/questions', JSON.stringify({question,previous_question_id:parent,business_date:'2026-12-04'}), {headers,timeout:'10s', tags:{name:'submit'}});
  if (!res.status) timedOut.add(1);
  if (res.status === 429) rejected.add(1);
  if (res.status !== 202) return null;
  received.add(Date.now()-begin);
  const id=res.json('id');
  const read=http.get(api+'/api/questions/'+id,{headers,timeout:'10s',tags:{name:'read'}});
  if (!read.status) timedOut.add(1);
  return read.status === 200 ? {id, result: read.json('result')} : null;
}

export default function () {
  const n = exec.scenario.iterationInTest;
  const key = __ENV.RUN_ID + '-' + n;
  const start = Date.now();
  const turns = cases[n % cases.length].turns;
  let parent = null;
  started.add(1);
  for (const [index, expected] of turns.entries()) {
    const response = turn(expected.question, parent, index === 0 ? key : key + '-reply-' + index);
    if (!response || !response.result || response.result.action !== expected.action ||
        !Object.entries(expected.facts || {}).every(([name, value]) => response.result.hotel_facts[name] === value)) {
      errors.add(1);
      return;
    }
    if (index === 0) first.add(Date.now() - start);
    parent = response.id;
  }
  completed.add(1);
  final.add(Date.now() - start);
}
export function handleSummary(data) {
  const names=['cases_started','cases_completed','case_errors','rejected','timeouts','dropped_iterations','accept_ms','first_guidance_ms','complete_guidance_ms'];
  const metrics={};
  for (const name of names) metrics[name]=data.metrics[name]?.values||{};
  return {[__ENV.SUMMARY]:JSON.stringify(metrics,null,2)};
}
