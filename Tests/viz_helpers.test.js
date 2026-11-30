// Run:  node tests/viz_helpers.test.js [path/to/Visualization.html]
// Extracts the pure helper block from the page and tests it without a browser.
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const htmlPath = process.argv[2] || "Visualization.html";
const html = fs.readFileSync(htmlPath, "utf8");
const m = html.match(/\/\/ ==== BEGIN viz-helpers[\s\S]*?\/\/ ==== END viz-helpers ====/);
assert(m, "helper block markers not found in " + htmlPath);
const ctx = vm.createContext({ URLSearchParams, console });
vm.runInContext(m[0] + "\nthis.api = {METRIC_META,toNum,hoursInYear,recordValue,aggregateMetric,groupRecords,matchesFilters,filtersToParams,filtersFromParams,csvEscape,buildCsv,plotlyTracesToRows};", ctx);
const A = ctx.api;

let passed = 0;
function test(name, fn) { fn(); passed++; console.log("PASS", name); }

test("missing values stay missing (never 0)", () => {
  assert.strictEqual(A.toNum(null), null);
  assert.strictEqual(A.toNum(undefined), null);
  assert.strictEqual(A.toNum(""), null);
  assert.strictEqual(A.toNum("abc"), null);
  assert.strictEqual(A.toNum(0), 0);              // a real zero is kept
  assert.strictEqual(A.toNum("12.5"), 12.5);
});

test("sum aggregate: all-missing group is null, not 0; real zero is 0", () => {
  assert.strictEqual(A.aggregateMetric([{ co2_mass_short_tons: null }, {}], "co2_mass_short_tons"), null);
  assert.strictEqual(A.aggregateMetric([{ co2_mass_short_tons: 0 }], "co2_mass_short_tons"), 0);
  assert.strictEqual(A.aggregateMetric([{ co2_mass_short_tons: 5 }, { co2_mass_short_tons: null }, { co2_mass_short_tons: 7 }], "co2_mass_short_tons"), 12);
});

test("intensity aggregates as total/total, not average or sum of ratios", () => {
  const recs = [
    { co2_mass_short_tons: 100, gross_load_mwh: 50 },   // 2.0
    { co2_mass_short_tons: 300, gross_load_mwh: 300 },  // 1.0
  ];
  assert.strictEqual(A.aggregateMetric(recs, "co2_intensity"), 400 / 350);
  assert.notStrictEqual(A.aggregateMetric(recs, "co2_intensity"), 3);     // sum of ratios
  assert.notStrictEqual(A.aggregateMetric(recs, "co2_intensity"), 1.5);   // mean of ratios
});

test("division by zero / missing denominator is undefined, not 0 or Infinity", () => {
  assert.strictEqual(A.recordValue({ co2_mass_short_tons: 10, gross_load_mwh: 0 }, "co2_intensity"), null);
  assert.strictEqual(A.recordValue({ co2_mass_short_tons: 10, gross_load_mwh: null }, "co2_intensity"), null);
  assert.strictEqual(A.recordValue({ co2_mass_short_tons: null, gross_load_mwh: 10 }, "co2_intensity"), null);
  assert.strictEqual(A.recordValue({ co2_mass_short_tons: 0, gross_load_mwh: 10 }, "co2_intensity"), 0);
  // records with an undefined ratio are left out of the group total/total
  const recs = [{ co2_mass_short_tons: 10, gross_load_mwh: 0 }, { co2_mass_short_tons: 20, gross_load_mwh: 10 }];
  assert.strictEqual(A.aggregateMetric(recs, "co2_intensity"), 2);
  assert.strictEqual(A.aggregateMetric([recs[0]], "co2_intensity"), null);
});

test("heat rate", () => {
  assert.strictEqual(A.recordValue({ heat_input_mmbtu: 9000, gross_load_mwh: 1000 }, "heat_rate"), 9);
});

test("operating utilization uses 8760 / 8784 (leap) hours", () => {
  assert.strictEqual(A.hoursInYear(2023), 8760);
  assert.strictEqual(A.hoursInYear(2024), 8784);
  assert.strictEqual(A.hoursInYear(1900), 8760);
  assert.strictEqual(A.hoursInYear(2000), 8784);
  assert.strictEqual(A.hoursInYear(null), null);
  assert.strictEqual(A.recordValue({ sum_of_the_operating_time: 4380, reporting_year: 2023 }, "operating_utilization_pct"), 50);
  assert.strictEqual(A.recordValue({ sum_of_the_operating_time: 4380, reporting_year: null }, "operating_utilization_pct"), null);
  // group = total hours / total available hours
  const g = [{ sum_of_the_operating_time: 8760, reporting_year: 2023 }, { sum_of_the_operating_time: 0, reporting_year: 2023 }];
  assert.strictEqual(A.aggregateMetric(g, "operating_utilization_pct"), 50);
});

const rows = [
  { state: "KY", reporting_year: 2023, primary_fuel_type: "Coal", unit_type: "Boiler", so2_controls: "Scrubber", nox_controls: "SCR", gross_load_mwh: 1000, sum_of_the_operating_time: 7000 },
  { state: "OH", reporting_year: 2024, primary_fuel_type: "Natural Gas", unit_type: "Turbine", so2_controls: null, nox_controls: "SCR", gross_load_mwh: null, sum_of_the_operating_time: 100 },
];
test("filters: years/states/fuel/unit type/controls", () => {
  assert.strictEqual(rows.filter(r => A.matchesFilters(r, { years: ["2023"] })).length, 1);
  assert.strictEqual(rows.filter(r => A.matchesFilters(r, { states: ["OH", "KY"] })).length, 2);
  assert.strictEqual(rows.filter(r => A.matchesFilters(r, { fuel: "Coal" })).length, 1);
  assert.strictEqual(rows.filter(r => A.matchesFilters(r, { unit_type: "Turbine" })).length, 1);
  assert.strictEqual(rows.filter(r => A.matchesFilters(r, { so2_control: "Scrubber" })).length, 1);
  assert.strictEqual(rows.filter(r => A.matchesFilters(r, { nox_control: "SCR" })).length, 2);
});
test("filters: a missing value never satisfies a minimum", () => {
  assert.strictEqual(rows.filter(r => A.matchesFilters(r, { min_gross_load: 0 })).length, 1);   // null load excluded even at 0
  assert.strictEqual(rows.filter(r => A.matchesFilters(r, { min_gross_load: 500 })).length, 1);
  assert.strictEqual(rows.filter(r => A.matchesFilters(r, { min_op_time: 50 })).length, 2);
  assert.strictEqual(rows.filter(r => A.matchesFilters(r, { min_op_time: 5000 })).length, 1);
});

test("filters round-trip through URL parameters", () => {
  const f = { years: ["2022", "2023"], states: ["KY", "OH"], fuel: "Natural Gas", unit_type: "Boiler", so2_control: "Wet Scrubber", min_gross_load: 1000.5, min_op_time: 0 };
  const qs = A.filtersToParams(f).toString();
  const back = A.filtersFromParams(new URLSearchParams(qs));
  assert.deepStrictEqual(JSON.parse(JSON.stringify(back)), f);
  assert.deepStrictEqual(JSON.parse(JSON.stringify(A.filtersFromParams(new URLSearchParams("")))), {});
  assert.strictEqual(A.filtersToParams(f).get("states"), "KY,OH");   // same names the backend reads
});

test("CSV escaping and metadata header", () => {
  assert.strictEqual(A.csvEscape('a,"b"'), '"a,""b"""');
  assert.strictEqual(A.csvEscape(null), "");
  const csv = A.buildCsv({ chart: "X", filters: { states: ["KY"] } }, ["series", "x", "y"], [["a", 1, 2]]);
  assert.strictEqual(csv, '# chart: X\n# filters: {"states":["KY"]}\nseries,x,y\na,1,2\n');
});

test("Plotly traces flatten: gaps stay blank, heatmap and map handled", () => {
  const line = A.plotlyTracesToRows([{ name: "KY", x: ["2022", "2023"], y: [5, null] }]);
  assert.deepStrictEqual(JSON.parse(JSON.stringify(line)), [["KY", "2022", 5, "", ""], ["KY", "2023", "", "", ""]]);
  const heat = A.plotlyTracesToRows([{ type: "heatmap", name: "h", x: ["A", "B"], y: ["A", "B"], z: [[1, 0.5], [0.5, 1]] }]);
  assert.strictEqual(heat.length, 4);
  const geo = A.plotlyTracesToRows([{ type: "scattergeo", name: "g", lon: [-84], lat: [38], text: ["Plant"], marker: { color: [12] } }]);
  assert.deepStrictEqual(JSON.parse(JSON.stringify(geo)), [["g", -84, 38, 12, "Plant"]]);
});

console.log(`\n${passed} passed`);
