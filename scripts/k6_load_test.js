// Real-deployment load test (requires k6 + a running gateway).
//   docker compose up --build -d
//   k6 run -e BASE_URL=http://localhost:8000 -e GATEWAY_API_KEY=sk-gw-... \
//     scripts/k6_load_test.js
import http from "k6/http";
import { check } from "k6";

export const options = {
  stages: [
    { duration: "30s", target: 20 },
    { duration: "1m", target: 20 },
    { duration: "30s", target: 0 },
  ],
  thresholds: {
    http_req_failed: ["rate<0.05"],
    http_req_duration: ["p(95)<2000"],
  },
};

const BASE_URL = __ENV.BASE_URL || "http://localhost:8000";
const API_KEY = __ENV.GATEWAY_API_KEY || "";

export default function () {
  const res = http.post(
    `${BASE_URL}/v1/chat/completions`,
    JSON.stringify({
      model: __ENV.MODEL || "stub-model",
      messages: [{ role: "user", content: "load test prompt" }],
      temperature: 0.7, // non-deterministic: exercises upstream, not cache
    }),
    {
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${API_KEY}`,
      },
    }
  );
  check(res, {
    "status is 200": (r) => r.status === 200,
    "has provider header": (r) => r.headers["X-Provider"] !== undefined,
  });
}
