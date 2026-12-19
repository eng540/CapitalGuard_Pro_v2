import { describe, expect, it } from "vitest";
import { recordedCandleWindow, recordedChartPlan, recordedShare } from "./recommendation-chart-values";
import { exampleMarket, unavailableMarket } from "@/components/__fixtures__/recommendation-chart";

const timeline = [{event_type: "TP2", event_timestamp: "2026-12-18T08:24:00Z"}];

describe("display-only compatibility for older Core reads", () => {
  it("keeps target order, price precision, and an explicit zero allocation", () => {
    const plan = recordedChartPlan({entry:100, stop_loss:"90.2500", targets:[{price: "115.00000001", percent:"0"}, 130], timeline});
    expect(plan.levels.map(({kind,number,price,share_pct}) => [kind,number,price,share_pct])).toEqual([
      ["entry",null,"100",null], ["stop",null,"90.2500",null],
      ["target",1,"115.00000001","0"], ["target",2,"130",null],
    ]);
    expect(plan.events).toEqual(timeline);
    expect(plan.levels.every(item => item.distance_pct === null && item.reward_risk === null)).toBe(true);
  });

  it("keeps SHORT targets in recorded order, not sorted or inferred", () => {
    const plan = recordedChartPlan({entry:"100", stop_loss:105, targets:[95, {price:"90.2500", close_percent:50}], timeline:[]});
    expect(plan.levels.map(item => item.price)).toEqual(["100","105","95","90.2500"]);
    expect(plan.levels[3].share_pct).toBe("50");
  });

  it("withholds malformed or unavailable values independently, without inferring a complementary share", () => {
    const plan = recordedChartPlan({entry:0, stop_loss:Infinity, targets:[false, {price:"0x11"}, {price:"1e-8",close_percent:null, percent:60}, {price:2e-8, percent:35}], timeline});
    expect(plan.levels.map(item => item.price)).toEqual([null,null,null,null,"1e-8","2e-8"]);
    expect(plan.levels.map(item => item.share_pct)).toEqual([null,null,null,null,null,"35"]);
    expect(plan.events).toEqual(timeline);
  });

  it.each([undefined, []])("keeps saved entry and stop when the raw targets list is absent or empty (%s)", targets => {
    const plan = recordedChartPlan({entry:100, stop_loss:90, targets, timeline:[]});
    expect(plan.levels.map(item => item.price)).toEqual(["100","90"]);
  });

  it.each([false, -1, 101, "0x10", NaN, "Infinity", null])("rejects invalid share %s", value => {
    expect(recordedShare(value)).toBeNull();
  });

  it("keeps equal valid prices and their labels rather than dropping levels", () => {
    const plan = recordedChartPlan({entry:100, stop_loss:100, targets:[100], timeline});
    expect(plan.levels.map(item => [item.kind,item.price])).toEqual([["entry","100"],["stop","100"],["target","100"]]);
  });
});

describe("recorded market window", () => {
  it("accepts a complete window definition with gaps in its actual candles, but not missing or inconsistent bounds", () => {
    const window = recordedCandleWindow(exampleMarket);
    expect(window?.start).toBe(Date.parse(exampleMarket.window_start) / 1000);
    expect(window?.end).toBe(Date.parse(exampleMarket.window_end) / 1000);
    expect(window?.slots.size).toBe(70);
    const first = exampleMarket.candles.rows[0];
    const outside = {...first, time: first.time - 3600};
    const offHour = {...first, time: first.time + 45};
    expect(recordedCandleWindow({...exampleMarket, candles:{status:"available",rows:[outside,offHour]}})).toBeNull();
    expect(recordedCandleWindow(unavailableMarket)).toBeNull();
    expect(recordedCandleWindow({...exampleMarket, window_start: exampleMarket.window_end})).toBeNull();
  });
});
