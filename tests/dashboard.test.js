const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { test } = require("node:test");
const vm = require("node:vm");

// Exercise the inline renderers without starting the polling loop or fetching data.
const html = readFileSync(join(__dirname, "../static/dashboard.html"), "utf8");
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];

function element() {
  return {
    children: [], style: {},
    append(...items) { this.children.push(...items); },
  };
}

function dashboard() {
  const table = element();
  const context = {
    URLSearchParams, location: { hash: "" }, localStorage: { getItem: () => null },
    document: {
      getElementById: () => table, createElement: element,
      createTextNode: textContent => ({ textContent }),
    },
  };
  vm.runInNewContext(script.split('$("tokenBtn").addEventListener')[0] + "\nthis.state = state;", context);
  return { table, ...context };
}

test("presets are inclusive and a custom range stays fixed across refreshes", () => {
  const { rangeParams, state } = dashboard();
  const now = new Date(2026, 0, 2, 14);
  for (const [days, start] of Object.entries({
    1: "2026-01-02", 7: "2025-12-27", 30: "2025-12-04",
    90: "2025-10-05", 365: "2025-01-03", month: "2026-01-01",
  })) {
    state.days = days;
    assert.deepEqual({ ...rangeParams(now) }, { from: start, to: "2026-01-02" });
  }
  state.days = "custom";
  state.custom = { from: "2024-02-29", to: "2024-03-01" };
  assert.deepEqual(rangeParams(now), state.custom);
  assert.deepEqual(rangeParams(new Date(2026, 0, 3)), state.custom);
});

test("single days have 24 clock hours including empty slots", () => {
  const { chartInterval, chartBuckets } = dashboard();
  const range = { from: "2026-12-19", to: "2026-12-19" };
  assert.equal(chartInterval(range), "hour");
  const buckets = chartBuckets(range, "hour");
  assert.equal(buckets.length, 24);
  assert.equal(buckets[0].key, "2026-12-19T00:00");
  assert.equal(buckets[9].label, "09:00");
  assert.equal(buckets[23].title, "2026-12-19  23:00–24:00");
});

test("intervals use calendar days and clip partial weeks and months to the selection", () => {
  const { chartInterval, chartBuckets } = dashboard();
  const from = "2024-01-01";
  assert.equal(chartInterval({ from, to: "2024-03-30" }), "day");
  assert.equal(chartInterval({ from, to: "2024-03-31" }), "week");
  assert.equal(chartInterval({ from, to: "2024-12-31" }), "week");
  assert.equal(chartInterval({ from, to: "2025-01-01" }), "month");
  const days = chartBuckets({ from: "2024-02-28", to: "2024-03-01" }, "day");
  assert.equal(days.length, 3);
  assert.equal(days[1].title, "2024-02-29 周四");
  const range = { from: "2025-12-31", to: "2026-01-06" };
  const weeks = chartBuckets(range, "week");
  assert.equal(weeks.length, 2);
  assert.equal(weeks[0].key, "2025-12-29");
  assert.equal(weeks[0].title, "2025-12-31 至 2026-01-04");
  assert.equal(weeks[1].title, "2026-01-05 至 2026-01-06");
  const months = chartBuckets(range, "month");
  assert.equal(months[0].key, "2025-12-01");
  assert.equal(months[1].title, "2026-01-01 至 2026-01-06");
});

test("chart totals include daily ledgers, partial call counts and separate currencies", () => {
  const { chartTotals, fmtCalls } = dashboard();
  const totals = chartTotals([
    { bucket: "2026-06-15", tokens: { total: 24 }, calls: null, known_calls: 2, cost: { USD: 1 } },
    { bucket: "2026-06-15T12:00", tokens: { total: 12 }, calls: 1, known_calls: 1,
      cost: { USD: 0.5, CNY: 0 } },
  ]);
  assert.equal(totals.tokens, 36);
  assert.equal(fmtCalls(totals), "≥ 3");
  assert.deepEqual({ ...totals.cost }, { USD: 1.5, CNY: 0 });
  assert.equal(fmtCalls(chartTotals([])), "0");
});

test("client table keeps every currency, zero and small known amounts", () => {
  const { renderClients, table } = dashboard();
  renderClients([{ bucket: "dsh", tokens: { total: 1 }, calls: 1,
    cost: { EUR: 2, JPY: 0, USD: 0.000001, CNY: 5 } }]);
  const row = table.children[0].children[1];
  assert.equal(row.children[5].textContent, "EUR 2.00 + JPY 0.00 + $0.00000100 + ¥5.00");
});

test("unknown amounts and plans stay distinct from reported GOAT credits", () => {
  const { renderProviders, table } = dashboard();
  const base = { provider: "commandcode", label: "CommandCode", tokens: {}, calls: 1 };
  renderProviders({ by_provider: [
    { ...base, cost_mode: "unknown", cost: null },
    { ...base, cost_mode: "included", cost: {} },
    { ...base, cost_mode: "reported", cost: { USD: 1 } },
  ] });
  const cells = table.children[0].children.slice(1).map(row => [
    row.children[5].textContent, row.children[6].children[0].textContent,
  ]);
  assert.deepEqual(cells, [["未定价", "未知"], ["套餐内", "订阅"], ["≈ $1.00", "GOAT 额度"]]);
});
