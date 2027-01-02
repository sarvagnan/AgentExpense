// Guesses for typed words from a small made-up history. Each case is a kind of guess that went wrong before.
import test from "node:test";
import assert from "node:assert/strict";
import { buildSentence } from "../app/live/builder.ts";
import { setMoneySettings } from "../scripts/formatting.mjs";

const CARD = "Liabilities:Card:Cedar",
  BANK = "Assets:Bank:Alder",
  WALLET = "Assets:Wallet:Moss",
  CASEY = "Casey:Lent:Meals",
  CLOUD = "Expenses:Subscriptions:Cloud Nest";
const payments = {
  [CARD]: { kind: "card", currency: "INR", label: "Cedar card", aliases: ["cedar"] },
  [BANK]: { kind: "bank", currency: "INR", label: "Alder bank", aliases: ["alder"] },
  [WALLET]: { kind: "wallet", currency: "INR", label: "Moss wallet", aliases: ["moss"] },
  [CASEY]: { kind: "person", currency: "INR", label: "Casey", aliases: ["cloudnest"] },
};
/** The newest entry comes first, as the core publishes them. */
const past = (name, account, pay, amount, more = {}) => ({
  name,
  account,
  pay,
  amount: String(amount),
  currency: "INR",
  pattern: null,
  ...more,
});
const history = [
  past("Fablemart — oats and milk", "Expenses:Fablemart:Groceries:Oats", CARD, 640),
  past("Fablemart — pears", "Expenses:Fablemart:Groceries:Pears", CARD, 212),
  past("Fablemart — rice and beans", "Expenses:Fablemart:Groceries", CARD, 1310),
  past("Fernville flat electricity bill", "Expenses:Utilities:Electricity:Fernville", BANK, 1447),
  past("Fernville flat rent", "Expenses:Housing:Rent:Fernville", BANK, 20000),
  past("Fernville flat rent", "Expenses:Housing:Rent:Fernville", BANK, 20000),
  past("Quill Net — Fernville flat internet", "Expenses:Housing:Internet:Fernville", BANK, 900),
  past("Cloud Nest subscription", "Expenses:Subscriptions:Cloud Nest", CARD, 12, {
    currency: "USD",
    pattern: "sub",
  }),
  past("Cloud Nest subscription", "Expenses:Subscriptions:Cloud Nest", CARD, 12, {
    currency: "USD",
    pattern: "sub",
  }),
  past("Paper Lantern", "Expenses:Subscriptions:Lantern Press", CARD, 300, {
    pattern: "sub",
    typed: "bedtime stories renewed",
  }),
  past("Tern Cabs — home to Juniper Table", "Expenses:Travel:Taxi", BANK, 180, { pattern: "ride" }),
  past("Moss wallet top-up", WALLET, BANK, 500),
  past("Casey paid back for dinner", CASEY, BANK, 350, { pattern: "payback" }),
  past("Cedar card bill", CARD, BANK, 9000, { pattern: "cardbill" }),
  past("Cedar card bill", CARD, BANK, 8000, { pattern: "cardbill" }),
  past("Cedar card bill", CARD, BANK, 7000, { pattern: "cardbill" }),
  past("Kestrel Books — The Long Way", "Expenses:Kestrel Books:Novels:The Long Way", CARD, 399),
];
const data = { people: ["Casey"], payments, history };
const guess = (text, files = false, from = data) => {
  setMoneySettings({ locale: "en-IN", defaultCurrency: "INR" });
  const { pattern, fields } = buildSentence(text, from, {}, files, "2026-11-02");
  const value = (key) => fields[key]?.value;
  return {
    pattern,
    fields,
    amount: value("amount"),
    pay: value("pay"),
    category: value("category"),
  };
};

test("an order from a shop gets the shop's category, not the last item's", () => {
  assert.equal(guess("Fablemart order").category, "Expenses:Fablemart:Groceries");
  assert.equal(guess("book from Kestrel Books").category, "Expenses:Kestrel Books:Novels");
  assert.equal(guess("Kestrel Books the long way").category, history.at(-1).account);
});

test("an amount is usual only when it repeats, in the currency of the price", () => {
  assert.equal(guess("Fablemart order", true).amount, "");
  assert.equal(guess("Fablemart order", true).fields.amount.source, "agent");
  assert.equal(guess("Fernville flat rent").amount, "20000");
  const cloud = guess("Cloud Nest");
  assert.equal(cloud.amount, "12");
  assert.equal(cloud.fields.currency.value, "USD");
  // A typed amount is in the money that pays.
  assert.equal(guess("Cloud Nest 950").fields.currency.value, "INR");
});

test("a file's amount is read from the file, and the other guesses stay", () => {
  const rent = guess("Fernville flat rent", true);
  assert.equal(rent.amount, "");
  assert.equal(rent.fields.amount.source, "agent");
  assert.equal(rent.fields.amount.shown, "amount from your upload");
  assert.equal(rent.pay, BANK);
  assert.equal(rent.category, "Expenses:Housing:Rent:Fernville");
  assert.equal(guess("Fernville flat rent 21000", true).amount, "21000");
});

test("a place name alone names no payee", () => {
  assert.equal(guess("Fernville museum ticket 60").category, "");
  assert.equal(guess("Fernville electricity 1100").category, history[3].account);
});

test("words typed for an earlier entry find it again, joined or shortened", () => {
  assert.equal(guess("bedtime stories").category, "Expenses:Subscriptions:Lantern Press");
  assert.equal(guess("CloudNest").category, CLOUD);
  assert.equal(guess("Cloud Nest subsc").category, CLOUD);
});

test("a small number that counts or names something is not the amount", () => {
  for (const [text, amount] of [
    ["2 museum tickets 60", "60"],
    ["2 year subscription to Cloud Nest", "12"],
    ["dinner (order 2) 928", "928"],
    ["dinner at 24 Oaks", ""],
    ["dinner at 24 Oaks 1819", "1819"],
    ["at Cafe 24 90", "90"],
    ["coffee at Cafe 24, 9.50 cash", "9.50"],
    ["90 at Cafe 24", "90"],
    ["lunch at Cafe 24", "24"],
    ["5 snacks", "5"],
    ["20 waiting charges for the cab", "20"],
    ["90 auto to the station", "90"],
    ["50 rupees tea", "50"],
    ["5 dollars lunch", "5"],
    ["80 tolls", "80"],
    ["24 eggs 180", "180"],
    ["2 museum tickets", ""],
    ["cashback 2", "2"],
  ])
    assert.equal(guess(text).amount, amount, text);
});

test("a person pays only when the words say so", () => {
  assert.equal(guess("cloudnest subscription").pay, CARD);
  assert.equal(guess("lunch 400 paid by Casey").pay, CASEY);
  assert.notEqual(guess("lunch with Casey 400").pay, CASEY);
});

test("money from a person, to a wallet or for the card bill reads the right way round", () => {
  for (const text of ["350 from Casey for dinner", "Casey pays me for dinner"]) {
    assert.equal(guess(text).pattern, "payback", text);
    assert.equal(guess(text).pay, BANK, text);
  }
  for (const text of ["1299 from Fablemart", "900 from Heronfield shoes"])
    assert.equal(guess(text).pattern, "new", text);
  assert.equal(guess("300 bus from the airport").pattern, "new");
  const topUp = guess("500 top up to Moss wallet");
  assert.deepEqual([topUp.pay, topUp.category], [BANK, WALLET]);
  const bill = guess("cedar card bill 9500");
  assert.deepEqual([bill.pattern, bill.pay, bill.category], ["cardbill", BANK, CARD]);
  assert.equal(guess("credit card bill 9500").pay, BANK);
});

test("money paid back to a person is not money that came in", () => {
  for (const text of [
    "repaid Casey 640",
    "I paid back Casey 640",
    "returned 640 to Casey",
    "repayment to Casey 640",
    "sent Casey my share 640",
  ])
    assert.notEqual(guess(text).pattern, "payback", text);
  assert.equal(guess("repaid Casey 640").category, "");
  for (const text of [
    "Casey paid back 640",
    "casey repaid 640",
    "Robin returned 640",
    "640 paid back by Casey",
    "Casey paid me back 640",
  ])
    assert.equal(guess(text).pattern, "payback", text);
});

test("a currency word names the currency, and the ledger's own dollars come first", () => {
  const read = (text, from = data) => {
    const { fields } = buildSentence(text, from, {}, false, "2026-12-31");
    return [fields.amount.value, fields.currency.value];
  };
  assert.deepEqual(read("museum shop 12 dollars"), ["12", "USD"]);
  assert.deepEqual(read("museum shop 15 pounds"), ["15", "GBP"]);
  assert.deepEqual(read("museum shop 40 rupees"), ["40", "INR"]);
  assert.deepEqual(read("museum shop 40 bucks"), ["40", "INR"]);
  assert.equal(read("2 pounds of flour 90")[1], "INR");
  const travel = { ...payments, "Assets:Bank:Wren": { kind: "bank", currency: "SGD" } };
  assert.equal(read("museum shop 12 dollars", { ...data, payments: travel })[1], "SGD");
});

test("people at a table are not the price, and a shop named after a person is a shop", () => {
  assert.equal(guess("dinner for 4 at Juniper Table 5200").amount, "5200");
  assert.equal(guess("party for 20 snacks 4500").amount, "4500");
  assert.equal(guess("tea for 40 at Juniper Table 200").amount, "40");
  assert.notEqual(guess("paint from Casey's Hardware 610").pattern, "payback");
  assert.equal(guess("got 450 from Casey for the cab").pattern, "payback");
  assert.deepEqual(
    [guess("paid Casey back 600").pattern, guess("paid Casey back 600").category],
    ["new", ""],
  );
});

test("a currency word before a thing, or a weight, is not the price", () => {
  for (const [text, amount] of [
    ["3 pound cakes 250", "250"],
    ["2 buck converters 350", "350"],
    ["2 pounds potatoes 90", "90"],
    ["coffee at 9 120", "120"],
    ["dinner for 4 at 8 2500", "2500"],
    ["12 dollars for lunch", "12"],
    ["2 pounds of flour 90", "90"],
    ["6 pounds 50", "6"],
    ["50 rupee auto to sector 62", "50"],
    ["20 rupee parking 45 min", "20"],
    ["eggs at 8 rupees 30 pcs", "8"],
    ["tea at 10 rupees 20 cups", "10"],
    ["12 dollar uber 30 min", "12"],
  ])
    assert.equal(guess(text).amount, amount, text);
  assert.equal(buildSentence("5 pounds potatoes", data).fields.currency.value, "INR");
});

test("an account named after a person is that person, not what the money was for", () => {
  const flat = "Robin:Accounts Payable:Coffee";
  const from = {
    ...data,
    people: ["Casey", "Robin"],
    payments: { ...payments, [flat]: { kind: "person", currency: "INR", label: null } },
  };
  assert.equal(guess("coffee 300", false, from).pattern, "dining");
  assert.equal(guess("350 from Robin for coffee", false, from).pattern, "payback");
  assert.equal(guess("coffee 300 paid by Robin", false, from).pay, flat);
});

test("a cab to a restaurant is no guide to dinner there", () => {
  const dinner = guess("dinner at Juniper Table 900");
  assert.deepEqual([dinner.pattern, dinner.category], ["dining", ""]);
});

test("the account nearly every payment uses is suggested only after enough of them", () => {
  const often = Array.from({ length: 12 }, (_, i) =>
    past(`Shop ${"abcdefghijkl"[i]}x`, "Expenses:Misc", i === 5 ? BANK : CARD, 10 + i),
  );
  assert.equal(guess("wool scarf 80", false, { ...data, history: often }).pay, CARD);
  assert.equal(guess("wool scarf 80", false, { ...data, history: often.slice(0, 6) }).pay, "");
});

test("guesses stay quick on a long history", () => {
  const long = Array.from({ length: 5000 }, (_, i) => ({
    ...history[i % history.length],
    name: `${history[i % history.length].name} ${i.toString(26).replace(/\d/g, "q")}`,
  }));
  const from = { ...data, history: long };
  guess("Fablemart order", false, from);
  /* oxlint-disable clock/no-wall-clock-in-tests */
  const start = performance.now();
  for (let i = 0; i < 20; i++)
    guess("Fernville flat electricity bill from Alder 1200", false, from);
  // A budget with much room, for a busy machine: it takes about 5 ms.
  assert.ok((performance.now() - start) / 20 < 150);
  /* oxlint-enable clock/no-wall-clock-in-tests */
});
