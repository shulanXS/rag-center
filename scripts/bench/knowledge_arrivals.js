import http from 'k6/http';
import exec from 'k6/execution';
import {Counter, Trend} from 'k6/metrics';

const latency = new Trend('final_response_ms', true);
const simpleLatency=new Trend('single_question_ms',true);
const multiLatency=new Trend('multi_question_ms',true);
const complete = new Counter('completed_tasks');
const failed = new Counter('failed_tasks');
const statuses = {};
for (const s of ['answer', 'partial', 'clarify', 'insufficient']) statuses[s] = new Counter('status_' + s);
const prompt = new Counter('prompt_tokens');
const output = new Counter('output_tokens');
const queries = JSON.parse(open('../../eval/fixtures/knowledge_load.json'));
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
  const body=JSON.stringify({question:queries[pos], mode:__ENV.KNOWLEDGE_MODE, supplement:__ENV.KNOWLEDGE_SUPPLEMENT==='1'});
  const reply=http.post(url+(search?'/api/search':'/api/answers'),body,{headers,timeout:'125s'});
  let ok=false;
  if(search && reply.status===200) {
    ok=Array.isArray(reply.json('results'));
  } else if(!search && reply.status===200) {
    const payload=reply.json();
    const receipt=http.get(url+'/api/answers/'+payload.id,{headers,timeout:'10s'});
    ok=receipt.status===200 && receipt.json('id')===payload.id && receipt.json('status')===payload.status;
    if(ok && statuses[payload.status]) statuses[payload.status].add(1);
    for(const usage of payload.model_usage) {
      prompt.add(usage.prompt_eval_count || 0);
      output.add(usage.eval_count || 0);
    }
  }
  if(ok){complete.add(1);const ms=Date.now()-since;latency.add(ms);(pos===0||pos===4?multiLatency:simpleLatency).add(ms);}else{failed.add(1);}
}
export function handleSummary(data) {
  const result={supplement:__ENV.KNOWLEDGE_SUPPLEMENT==='1',mode:__ENV.KNOWLEDGE_MODE,duration:__ENV.KNOWLEDGE_DURATION,per_minute:Number(__ENV.KNOWLEDGE_PER_MINUTE)};
  const keys=['completed_tasks','failed_tasks','dropped_iterations','iterations','final_response_ms','http_req_failed',
    'single_question_ms','multi_question_ms','http_req_blocked','http_req_connecting','prompt_tokens','output_tokens',...Object.keys(statuses).map(s=>'status_'+s)];
  for(const key of keys) result[key]=data.metrics[key]?data.metrics[key].values:null;
  return {[__ENV.KNOWLEDGE_OUT]:JSON.stringify(result,null,2)};
}

