import http from 'k6/http';
import {Counter, Trend} from 'k6/metrics';

const latency = new Trend('final_response_ms', true);
const complete = new Counter('completed_tasks');
const failed = new Counter('failed_tasks');
const queries = JSON.parse(open('../../eval/fixtures/handbook_load.json'));
const url = 'http://127.0.0.1:18865';
const search = __ENV.HANDBOOK_PHASE === 'search';
export const options = {
  scenarios: {employee: {executor:'constant-arrival-rate',rate:Number(__ENV.HANDBOOK_PER_MINUTE),
    timeUnit:'1m',duration:__ENV.HANDBOOK_DURATION,preAllocatedVUs:8,maxVUs:16,gracefulStop:'120s'}},
  summaryTrendStats:['avg','med','p(95)','max'],
};
export default function () {
  const since=Date.now();
  const headers={'Content-Type':'application/json','Cookie':__ENV.HANDBOOK_SESSION,'Origin':url};
  const body=JSON.stringify({question:queries[(__VU+__ITER)%queries.length]});
  const reply=http.post(url+(search?'/api/search':'/api/questions'),body,{headers,timeout:'110s'});
  let ok=false;
  if(search && reply.status===200) {
    ok=Array.isArray(reply.json('results'));
  } else if(!search && reply.status===202) {
    const receipt=http.get(url+'/api/questions/'+reply.json('id'),{headers,timeout:'10s'});
    ok=receipt.status===200 && receipt.json('state')==='completed';
  }
  if(ok){complete.add(1);latency.add(Date.now()-since);}else{failed.add(1);}
}
export function handleSummary(data) {
  const result={};
  for(const key of ['completed_tasks','failed_tasks','dropped_iterations','iterations','final_response_ms','http_req_failed']){
    result[key]=data.metrics[key]?data.metrics[key].values:null;
  }
  return {[__ENV.HANDBOOK_OUT]:JSON.stringify(result,null,2)};
}
