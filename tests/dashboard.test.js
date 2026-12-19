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
  vm.runInNewContext(script.split('$("tokenBtn").addEventListener')[0], context);
  return { table, ...context };
}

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
