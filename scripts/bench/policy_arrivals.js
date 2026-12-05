import http from 'k6/http';
import { sleep } from 'k6';
import exec from 'k6/execution';
import { SharedArray } from 'k6/data';
import { Counter, Trend } from 'k6/metrics';

const sessions = new SharedArray('local test users', () => JSON.parse(open(__ENV.SESSIONS)));
const accepted = new Counter('jobs_accepted');
const rejected = new Counter('jobs_rejected');
const errors = new Counter('job_errors');
const observed = new Trend('client_completion_ms', true);
const postTime = new Trend('submit_ms', true);
export const options = {
  scenarios: { questions: {executor:'constant-arrival-rate', rate:Number(__ENV.RATE), timeUnit:'1s',
    duration:__ENV.SECONDS+'s', preAllocatedVUs:64, maxVUs:224, gracefulStop:'180s'} },
  summaryTrendStats: ['med','p(95)','max','count'],
  systemTags:['method','name','status','scenario'],
};

// "wall" reproduces the first archived pilot measurements.
function milliseconds() {
  return __ENV.K6_TIMING_MODE === 'wall' ? Date.now() : exec.instance.currentTestRunDuration;
}

export default function () {
  const n = exec.scenario.iterationInTest;
  const headers = {'Content-Type':'application/json', Origin:'http://127.0.0.1:18765',
    Cookie:'policy_session='+sessions[n%sessions.length], 'Idempotency-Key':__ENV.RUN_ID+'-'+n};
  const start = milliseconds();
  const questions = ['上海出差酒店的标准是多少？','上海出差每天的餐费可以报多少？',
    '上海正式员工可以休几天带薪事假？','上海住宿超标能否特批？'];
  const response = http.post(__ENV.API+'/api/questions', JSON.stringify({
    question:questions[n%questions.length],grade:'P2',travel_date:__ENV.BUSINESS_DATE}),
    {headers,tags:{name:'submit'}});
  postTime.add(milliseconds()-start);
  if (response.status === 429) { rejected.add(1); return; }
  if (response.status !== 202) { errors.add(1); return; }
  accepted.add(1);
  const id = response.json('id');
  while (milliseconds()-start < 170000) {
    sleep(0.5);
    const res = http.get(__ENV.API+'/api/questions/'+id,{headers,tags:{name:'poll'}});
    if (res.status !== 200) { errors.add(1); return; }
    const state = res.json('state');
    if (state === 'completed') {
      const expected = n%4 === 3 ? 'insufficient' : 'answered';
      if (res.json('result.kind') !== expected) errors.add(1);
      observed.add(milliseconds()-start);
      return;
    }
    if (state === 'failed') { errors.add(1); return; }
  }
  errors.add(1);
}

export function handleSummary(data) {
  const metrics = {};
  for (const name of ['iterations','dropped_iterations','jobs_accepted','jobs_rejected','job_errors',
                      'client_completion_ms','submit_ms','vus_max']) {
    metrics[name] = data.metrics[name] ? data.metrics[name].values : {};
  }
  return { [__ENV.SUMMARY]: JSON.stringify(metrics) };
}
