import assert from "node:assert/strict";
import { test } from "node:test";
import { compactMoney, setMoneySettings } from "../scripts/formatting.mjs";

setMoneySettings({ locale: "en-IN", defaultCurrency: "INR" });

test("Compact INR rounding is symmetric across sign and unit boundaries", async (t) => {
  const cases = [
    [740, "₹740"],
    [999.49, "₹999"],
    [999.5, "₹1K"],
    [1000, "₹1K"],
    [1499.99, "₹1K"],
    [1500, "₹2K"],
    [7914.77, "₹8K"],
    [45000, "₹45K"],
    [99949.99, "₹100K"],
    [99950, "₹1.0L"],
    [100000, "₹1.0L"],
    [145000, "₹1.5L"],
    [150000, "₹1.5L"],
    [165294, "₹1.7L"],
  ];
  assert.ok(cases.length > 0);
  for (const [magnitude, expected] of cases) {
    await t.test(String(magnitude), () => {
      assert.equal(compactMoney(magnitude), expected);
      assert.equal(compactMoney(-magnitude), "−" + expected);
    });
  }
});

test("compact amounts that round to zero have no negative sign", () => {
  for (const value of [-0.4999, -0.01, -Number.EPSILON, -0, 0, 0.4999])
    assert.equal(compactMoney(value), "₹0");
  assert.equal(compactMoney(-0.5), "−₹1");
  assert.equal(compactMoney(0.5), "₹1");
});
