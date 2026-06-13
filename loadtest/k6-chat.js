// k6 load test for the LLM serving path.
//
// Drives concurrent chat-completions through the LiteLLM gateway (which routes
// to the local vLLM primary) to measure real throughput and latency under load,
// replacing the informal "~190 tok/s" figure with a captured benchmark.
//
// Varied prompts + temperature 0 so requests are deterministic but distinct.
// Runs against LiteLLM directly (not the semantic-cache proxy) so we measure the
// GPU serving path, not cache hits — and it exercises the master-key auth too.
//
// Run locally (port-forward LiteLLM to :4000):
//   LITELLM_MASTER_KEY=sk-... k6 run loadtest/k6-chat.js
// Or in-cluster (see loadtest/README.md) with LLM_BASE set to the service DNS.

import http from 'k6/http';
import { check } from 'k6';
import { Counter, Trend } from 'k6/metrics';

const completionTokens = new Counter('llm_completion_tokens');
const tokensPerReq = new Trend('llm_completion_tokens_per_req');
const e2eLatency = new Trend('llm_request_latency_ms', true);

const BASE = __ENV.LLM_BASE || 'http://localhost:4000';
const KEY = __ENV.LITELLM_MASTER_KEY || '';
const VUS = parseInt(__ENV.VUS || '8', 10);
const MAX_TOKENS = parseInt(__ENV.MAX_TOKENS || '128', 10);

const PROMPTS = [
  'Explain what a Kubernetes pod disruption budget does, briefly.',
  'In two sentences, what is a vector database used for?',
  'Describe the difference between a process and a thread.',
  'What is the CAP theorem? Keep it short.',
  'Give a one-paragraph overview of how TLS establishes a session.',
  'Explain blue-green deployment in a few sentences.',
  'What does idempotency mean for an HTTP API?',
  'Summarize how a bloom filter works.',
];

export const options = {
  scenarios: {
    steady_load: {
      executor: 'ramping-vus',
      startVUs: 0,
      stages: [
        { duration: '30s', target: VUS }, // ramp up
        { duration: '3m', target: VUS },  // hold — this is the measurement window
        { duration: '15s', target: 0 },   // ramp down
      ],
      gracefulStop: '30s',
    },
  },
  thresholds: {
    http_req_failed: ['rate<0.05'],          // <5% errors
    llm_request_latency_ms: ['p(95)<60000'], // p95 under the 60s upstream timeout
  },
};

export default function () {
  const prompt = PROMPTS[(__VU + __ITER) % PROMPTS.length];
  const res = http.post(
    `${BASE}/v1/chat/completions`,
    JSON.stringify({
      model: 'chat-default',
      messages: [{ role: 'user', content: prompt }],
      max_tokens: MAX_TOKENS,
      temperature: 0.0,
    }),
    {
      headers: {
        'Content-Type': 'application/json',
        Authorization: `Bearer ${KEY}`,
      },
      timeout: '90s',
    },
  );

  check(res, { 'status is 200': (r) => r.status === 200 });
  e2eLatency.add(res.timings.duration);

  if (res.status === 200) {
    try {
      const usage = res.json('usage');
      if (usage && usage.completion_tokens) {
        completionTokens.add(usage.completion_tokens);
        tokensPerReq.add(usage.completion_tokens);
      }
    } catch (_) {
      // non-JSON / unexpected body — counted as a check failure above
    }
  }
}

// Aggregate tokens/sec = llm_completion_tokens (total) / test duration.
// k6 prints llm_completion_tokens and the run duration in the summary; divide.
