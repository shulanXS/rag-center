import http from 'k6/http';
import exec from 'k6/execution';
import {Counter, Trend} from 'k6/metrics';

const latency = new Trend('final_response_ms', true);
const simpleLatency=new Trend('single_question_ms',true);
const multiLatency=new Trend('multi_question_ms',true);
const complete = new Counter('completed_tasks');
const failed = new Counter('failed_tasks');
const stageTrends = {};
const timedAnswers = new Counter('timed_answers');
if (__ENV.KNOWLEDGE_SERVER_DEFAULTS === '1') {
  for (const name of ['encode','retrieve','pack','first_content','model','prefill','decode','receipt','total']) {
    stageTrends[name] = new Trend('stage_' + name + '_ms', true);
  }
}
const statuses = {};
for (const s of ['answer', 'partial', 'clarify', 'insufficient']) statuses[s] = new Counter('status_' + s);
const prompt = new Counter('prompt_tokens');
const output = new Counter('output_tokens');
const queries = JSON.parse(open(__ENV.KNOWLEDGE_WORKLOAD || '../../eval/fixtures/knowledge_load.json'));
const followupLatency = new Trend('supplement_ms', true);
const followups = new Counter('supplement_attempts');
const novel = new Counter('supplement_with_new_evidence');
const url = __ENV.KNOWLEDGE_PUBLIC_URL || 'http://127.0.0.1:18965';
const search = __ENV.KNOWLEDGE_PHASE === 'search';
export const options = {
  scenarios: {employee: {executor:'constant-arrival-rate',rate:Number(__ENV.KNOWLEDGE_PER_MINUTE),
    timeUnit:'1m',duration:__ENV.KNOWLEDGE_DURATION,preAllocatedVUs:8,maxVUs:16,gracefulStop:'130s'}},
  summaryTrendStats:['avg','med','p(95)','max'],
};
export default function () {
  const since=Date.now();
  const headers={'Content-Type':'application/json','Cookie':__ENV.KNOWLEDGE_SESSION,'Origin':url};
  const pos=exec.scenario.iterationInTest % queries.length;
  const request = {question: queries[pos].question || queries[pos]};
  if (__ENV.KNOWLEDGE_SERVER_DEFAULTS !== '1') {
    request.mode = __ENV.KNOWLEDGE_MODE;
    request.supplement = __ENV.KNOWLEDGE_SUPPLEMENT === '1';
  }
  const body = JSON.stringify(request);
  const reply=http.post(url+(search?'/api/search':'/api/answers'),body,{headers,timeout:'125s'});
  let ok=false, attempted=false;
  if (!search && __ENV.KNOWLEDGE_SERVER_DEFAULTS === '1') {
    const header = reply.headers['Server-Timing'] || '';
    for (const part of header.split(',')) {
      const m = part.trim().match(/^(\w+);dur=(\d+(?:\.\d+)?)$/);
      if (m && stageTrends[m[1]]) {
        stageTrends[m[1]].add(Number(m[2]));
        if (m[1] === 'total') timedAnswers.add(1);
      }
    }
  }
  if(search && reply.status===200) {
    ok=Array.isArray(reply.json('results'));
  } else if(!search && reply.status===200) {
    const payload=reply.json();
    attempted=payload.supplement_attempted===true;
    if(attempted) followups.add(1);
    if(payload.supplement_new_evidence) novel.add(1);
    const receipt=http.get(url+'/api/answers/'+payload.id,{headers,timeout:'10s'});
    ok=receipt.status===200 && receipt.json('id')===payload.id && receipt.json('status')===payload.status;
    if(ok && statuses[payload.status]) statuses[payload.status].add(1);
    if(ok && __ENV.KNOWLEDGE_SERVER_DEFAULTS === '1') console.log(`qa-receipt ${pos} ${payload.id}`);
    for(const usage of payload.model_usage) {
      prompt.add(usage.prompt_eval_count || 0);
      output.add(usage.eval_count || 0);
    }
  }
  if(ok){complete.add(1);const ms=Date.now()-since;latency.add(ms);const compound=queries[pos].kind ? queries[pos].kind==='compound' : pos===0||pos===4;
    (compound?multiLatency:simpleLatency).add(ms);if(attempted)followupLatency.add(ms);}else{failed.add(1);}
}
export function handleSummary(data) {
  const result={supplement:__ENV.KNOWLEDGE_SUPPLEMENT==='1',mode:__ENV.KNOWLEDGE_MODE,duration:__ENV.KNOWLEDGE_DURATION,per_minute:Number(__ENV.KNOWLEDGE_PER_MINUTE)};
  if (__ENV.KNOWLEDGE_SERVER_DEFAULTS === '1') result.server_defaults = true;
  const keys=['supplement_ms','supplement_attempts','supplement_with_new_evidence','completed_tasks','failed_tasks','dropped_iterations','iterations','final_response_ms','http_req_failed',
    'single_question_ms','multi_question_ms','http_req_blocked','http_req_connecting','prompt_tokens','output_tokens',...Object.keys(statuses).map(s=>'status_'+s)];
  if (__ENV.KNOWLEDGE_SERVER_DEFAULTS === '1') {
    keys.push('timed_answers', ...Object.keys(stageTrends).map(s => 'stage_' + s + '_ms'));
  }
  for(const key of keys) result[key]=data.metrics[key]?data.metrics[key].values:null;
  return {[__ENV.KNOWLEDGE_OUT]:JSON.stringify(result,null,2)};
}

