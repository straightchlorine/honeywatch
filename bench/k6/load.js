// Dashboard visitors against the API, without the nginx cache in front of it.
// Started by bench/stress.sh; alone: k6 run -e BASE_URL=http://127.0.0.1:5061 bench/k6/load.js
import http from "k6/http";
import { sleep } from "k6";
import exec from "k6/execution";
import { Counter } from "k6/metrics";

const API = `${__ENV.BASE_URL || "http://127.0.0.1:5061"}/api/v1`;

// [name, seconds, visitors]. The first phase meets an API that has just started.
const PROFILES = {
  smoke: [["start", 10, 2]],
  stress: [["start", 25, 5], ["5", 15, 5], ["15", 20, 15], ["30", 20, 30], ["after", 15, 5]],
};
const PHASES = PROFILES[__ENV.PROFILE || "stress"];
const PAGES = ["overview", "sessions", "filter", "detail", "origins", "country", "credentials", "pulse", "payloads"];

const unfolded = new Counter("unfolded_lists");

export const options = {
  scenarios: {
    visitors: {
      executor: "ramping-vus",
      startVUs: PHASES[0][2],
      stages: PHASES.flatMap(([, seconds, visitors]) => [
        { duration: "1s", target: visitors },
        { duration: `${seconds - 1}s`, target: visitors },
      ]),
      gracefulRampDown: "30s",
      gracefulStop: "30s",
    },
  },
  thresholds: {
    http_req_failed: ["rate==0"],
    unfolded_lists: ["count==0"],
    // No limit, only there to get a line per phase and per page into the summary.
    ...Object.fromEntries(PHASES.map(([name]) => [`http_req_duration{phase:${name}}`, ["max>=0"]])),
    ...Object.fromEntries(PAGES.map((page) => [`http_req_duration{page:${page}}`, ["max>=0"]])),
  },
  summaryTrendStats: ["count", "med", "p(95)", "max"],
};

function phase() {
  let left = exec.instance.currentTestRunDuration / 1000;
  const found = PHASES.find(([, seconds]) => (left -= seconds) < 0);
  return (found || PHASES[PHASES.length - 1])[0];
}

// One dashboard page: its requests go out together, then the visitor reads for a while.
function open(page, paths) {
  const tags = { page, phase: phase() };
  const responses = http.batch(
    paths.map((path) => ["GET", API + path, null, { tags: { ...tags, name: path.split("?")[0] }, timeout: "60s" }]),
  );
  sleep(1 + Math.random() * 2);
  return responses;
}

const pick = (list) => list[Math.floor(Math.random() * list.length)];
const SORTS = ["interest", "recent", "duration", "active", "country"];
const list = (query) => `/sessions/?per_page=40&fold=true&${query}`;

// When the layout cannot be built in time the API serves the plain list: one row per
// session, so the page count is exactly total / 40.
function expectFolds(response) {
  if (response.status !== 200) return;
  const { pages, total } = response.json("meta");
  if (pages === Math.ceil(total / 40)) unfolded.add(1);
}

export function setup() {
  const get = (path) => http.get(API + path).json();
  return {
    countries: get("/stats/top-countries?top_n=30").map((c) => c.country_code).filter((c) => c !== "??"),
    sessions: get("/sessions/?per_page=100&sort=active").items.map((s) => s.id),
  };
}

const VISITS = {
  overview: () =>
    open("overview", [
      "/stats/map",
      "/stats/totals",
      "/stats/trend?period_days=7",
      "/stats/activity?bucket=day",
      "/stats/auth-outcomes",
      "/sessions/?per_page=20",
    ]),
  sessions: () => {
    const [first] = open("sessions", [list("sort=interest"), "/stats/outcomes", "/stats/top-countries?top_n=100"]);
    expectFolds(first);
    expectFolds(open("sessions", [list(`sort=${pick(SORTS)}`)])[0]);
    open("sessions", [list(`sort=${pick(SORTS)}&page=${2 + Math.floor(Math.random() * 300)}`)]);
  },
  filter: ({ countries }) =>
    open("filter", [
      list(
        pick([
          `sort=recent&country=${pick(countries)}`,
          `sort=interest&category=${pick(["active", "login", "failed", "probe"])}`,
          `sort=recent&has=${pick(["commands", "downloads", "success", "tcpip"])}`,
          `sort=recent&q=${Math.floor(Math.random() * 4096).toString(16).padStart(3, "0")}`,
        ]),
      ),
    ]),
  detail: ({ sessions }) => open("detail", [`/sessions/${pick(sessions)}`]),
  origins: () =>
    open("origins", ["/stats/countries?top_n=100", "/stats/asns?top_n=12", "/stats/ssh-clients", "/stats/fingerprints"]),
  country: ({ countries }) => open("country", [`/stats/countries/${pick(countries)}`]),
  credentials: () =>
    open("credentials", [
      "/stats/top-credentials?by=username&top_n=12",
      "/stats/top-credentials?by=password&top_n=60",
      "/stats/top-credentials?by=pair&top_n=10",
      "/stats/auth-outcomes",
      "/stats/password-composition",
    ]),
  pulse: () => open("pulse", ["/stats/heatmap", "/stats/activity?bucket=day", "/stats/trend?period_days=7"]),
  payloads: () => open("payloads", ["/stats/downloads?top_n=20", "/stats/tcpip-destinations?top_n=10"]),
};

export default function (data) {
  VISITS[pick(PAGES)](data);
}

export function handleSummary({ metrics }) {
  const line = (label, metric) => {
    const v = metrics[metric]?.values;
    if (!v || !v.count) return "";
    const ms = ["med", "p(95)", "max"].map((k) => `${Math.round(v[k])}`.padStart(8)).join("");
    return `${label.padEnd(14)}${`${v.count}`.padStart(9)}${ms}\n`;
  };

  const text =
    `${"".padEnd(14)} requests  median     p95     max (ms)\n` +
    PHASES.map(([name, , visitors]) => line(`${name === "start" || name === "after" ? `${name}, ` : ""}${visitors} visitors`, `http_req_duration{phase:${name}}`)).join("") +
    PAGES.map((page) => line(page, `http_req_duration{page:${page}}`)).join("") +
    `failed requests: ${metrics.http_req_failed.values.passes}, lists without folds: ${metrics.unfolded_lists?.values.count || 0}\n`;

  const out = { stdout: text };
  if (__ENV.OUT) out[__ENV.OUT] = JSON.stringify(metrics, null, 1);
  return out;
}
