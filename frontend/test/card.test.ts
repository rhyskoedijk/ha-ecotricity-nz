// @vitest-environment happy-dom
import { afterEach, describe, expect, it, vi } from "vitest";

import {
  CARD_TYPE,
  EcotricityBillCard,
  validateConfig,
  type EnergyCollection,
  type HomeAssistant,
} from "../src/ecotricity-bill-card";
import type { BillLayout } from "../src/bill";
import { CHANGES, LAYOUT } from "./fixtures";

interface StatisticRequest {
  type: string;
  statistic_id: string;
  fixed_period: { start_time: string; end_time: string };
}

/** A collection like the energy date picker's, whose range the test can change. */
class FakeCollection implements EnergyCollection {
  start = new Date("2026-09-29T11:00:00Z");
  end?: Date = new Date("2026-09-30T10:59:59.999Z");
  private callbacks: ((data: unknown) => void)[] = [];

  subscribe(callback: (data: unknown) => void): () => void {
    this.callbacks.push(callback);
    return () => {
      this.callbacks = this.callbacks.filter((item) => item !== callback);
    };
  }

  setPeriod(start: Date, end?: Date): void {
    this.start = start;
    this.end = end;
    for (const callback of this.callbacks) {
      callback({});
    }
  }

  get subscribers(): number {
    return this.callbacks.length;
  }
}

/** Days of daily charges the integration reports for any range; tests can change it. */
const charged = { days: 1 };

function fakeHass(connection: Record<string, unknown> = {}, layout: BillLayout = LAYOUT) {
  const requests: StatisticRequest[] = [];
  const commands: Record<string, unknown>[] = [];
  const hass: HomeAssistant = {
    connection,
    async callWS<T>(message: Record<string, unknown>): Promise<T> {
      if (String(message.type).startsWith("ecotricity_nz/")) {
        commands.push(message);
      }
      if (message.type === "ecotricity_nz/bill") {
        return layout as T;
      }
      if (message.type === "ecotricity_nz/bill_days") {
        return { days: charged.days } as T;
      }
      const request = message as unknown as StatisticRequest;
      requests.push(request);
      return { change: CHANGES.get(request.statistic_id) ?? null } as T;
    },
  };
  return { hass, requests, commands };
}

async function mount(config: Record<string, unknown>, hass: HomeAssistant): Promise<EcotricityBillCard> {
  const card = document.createElement(CARD_TYPE) as EcotricityBillCard;
  card.setConfig({ type: `custom:${CARD_TYPE}`, ...config });
  card.hass = hass;
  document.body.append(card);
  await settle(card);
  return card;
}

async function settle(card: EcotricityBillCard): Promise<void> {
  for (let i = 0; i < 5; i++) {
    await card.updateComplete;
    await new Promise((resolve) => setTimeout(resolve, 0));
  }
}

function text(card: EcotricityBillCard): string {
  return card.shadowRoot?.textContent?.replace(/\s+/g, " ") ?? "";
}

afterEach(() => {
  charged.days = 1;
  document.body.replaceChildren();
  vi.useRealTimers();
});

describe("ecotricity-bill-card", () => {
  it("shows the bill for the date picker's range", async () => {
    const collection = new FakeCollection();
    const { hass, requests } = fakeHass({ _energy_bill: collection });
    const card = await mount({ collection_key: "energy_bill", title: "Bill" }, hass);

    const shown = text(card);
    expect(shown).toContain("Network Charges [Example Lines]");
    expect(shown).toContain("Energy Charges [Ecotricity]");
    expect(shown).toContain("Import - Off-peak Usage");
    expect(shown).toContain("Daily Charges - Ecotricity");
    expect(shown).not.toContain("Uncontrolled");
    expect(shown).toContain("Other Charges");
    expect(shown).toContain("1 days");
    expect(shown).toContain("1.5951 $ per day");
    expect(shown).toContain("7.30 kWh");
    expect(shown).toContain("plus 0.40 kWh losses");
    // "@" has a column of its own, on each line with a unit price.
    const cells = (label: string) => {
      const row = [...(card.shadowRoot?.querySelectorAll("tbody tr") ?? [])].find((tr) =>
        tr.textContent?.includes(label),
      );
      return [...(row?.querySelectorAll("td") ?? [])].map((cell) => cell.textContent?.trim());
    };
    expect(cells("Import - Anytime Usage")).toEqual([
      "Import - Anytime Usage",
      "7.30 kWh",
      "plus 0.40 kWh losses",
      "@",
      "0.18 $ per kWh",
      "$1.39",
    ]);
    expect(cells("Daily Charges")).toEqual([
      "Daily Charges",
      "1 days",
      "",
      "@",
      "1.5951 $ per day",
      "$1.60",
    ]);
    expect(shown).toContain("0.18 $ per kWh");
    expect(shown).toContain("($0.91)");
    // Lines exclude GST, which is added once at the end.
    const footer = [...(card.shadowRoot?.querySelectorAll(".totals tr") ?? [])].map((row) =>
      row.textContent?.replace(/\s+/g, " ").trim(),
    );
    expect(footer.map((row) => row?.replace(/ \(?\$.*$/, ""))).toEqual([
      "Total Charges",
      "Electricity Charges",
      "GST",
      "Total",
    ]);
    expect(requests[0]?.fixed_period.start_time).toBe(collection.start.toISOString());
    // The day's last hour is asked for whole, not up to 23:59:59.999.
    expect(requests[0]?.fixed_period.end_time).toBe("2026-09-30T11:00:00.000Z");
  });

  it("asks for export compensation apart over each range it was costed without GST", async () => {
    const collection = new FakeCollection();
    collection.setPeriod(new Date("2026-12-30T11:00:00Z"), new Date("2027-01-04T10:59:59.999Z"));
    const layout = {
      ...LAYOUT,
      untaxed_export: [
        { start: "2026-12-31T11:00:00+00:00", end: "2027-01-02T03:00:00+00:00" },
        { start: "2027-01-03T03:00:00+00:00", end: null },
      ],
    };
    const { hass, requests } = fakeHass({ _energy_bill: collection }, layout);
    const card = await mount({ collection_key: "energy_bill" }, hass);

    const untaxed = requests
      .filter((request) => request.statistic_id === LAYOUT.totals.compensation)
      .map((request) => [request.fixed_period.start_time, request.fixed_period.end_time]);
    expect(untaxed).toContainEqual(["2026-12-31T11:00:00.000Z", "2027-01-02T03:00:00.000Z"]);
    expect(untaxed).toContainEqual(["2027-01-03T03:00:00.000Z", "2027-01-04T11:00:00.000Z"]);
    // The fake recorder gives every request the same change, so the two ranges add to double it.
    const compensation = CHANGES.get(LAYOUT.totals.compensation) ?? 0;
    expect(card._data?.untaxedCompensation).toBeCloseTo(compensation * 2);
  });

  it("asks for nothing more while export always carries GST", async () => {
    const { hass, requests } = fakeHass({ _energy_bill: new FakeCollection() });
    await mount({ collection_key: "energy_bill" }, hass);

    const compensation = requests.filter((request) => request.statistic_id === LAYOUT.totals.compensation);
    expect(compensation).toHaveLength(1);
  });

  it("asks for the ICP the card names, when more than one is set up", async () => {
    const { hass, commands } = fakeHass({ _energy_bill: new FakeCollection() });
    await mount({ collection_key: "energy_bill", icp: "0000654321ab1c2" }, hass);

    expect(commands.map((command) => command.type)).toEqual([
      "ecotricity_nz/bill",
      "ecotricity_nz/bill_days",
    ]);
    for (const command of commands) {
      expect(command.icp).toBe("0000654321ab1c2");
      expect(command).not.toHaveProperty("config_entry_id");
    }
  });

  it("asks for no ICP in particular when the card names none", async () => {
    const { hass, commands } = fakeHass({ _energy_bill: new FakeCollection() });
    await mount({ collection_key: "energy_bill" }, hass);

    expect(commands.length).toBeGreaterThan(0);
    for (const command of commands) {
      expect(command).not.toHaveProperty("icp");
      expect(command).not.toHaveProperty("config_entry_id");
    }
  });

  it("reads the statistics again when the range changes", async () => {
    const collection = new FakeCollection();
    const { hass, requests } = fakeHass({ _energy_bill: collection });
    const card = await mount({ collection_key: "energy_bill" }, hass);
    const first = requests.length;

    // A month, with usage imported for 23 days of it.
    charged.days = 23;
    collection.setPeriod(new Date("2026-08-31T12:00:00Z"), new Date("2026-09-30T10:59:59.999Z"));
    await settle(card);
    expect(requests.length).toBe(2 * first);
    expect(requests.at(-1)?.fixed_period.start_time).toBe("2026-08-31T12:00:00.000Z");
    // Daily charges are for the days charged, not the days in the range.
    expect(text(card)).toContain("23 days");
  });

  it("waits for the date picker to create its collection", async () => {
    const connection: Record<string, unknown> = {};
    const { hass, requests } = fakeHass(connection);
    const card = await mount({ collection_key: "energy_bill" }, hass);
    expect(requests).toHaveLength(0);

    connection._energy_bill = new FakeCollection();
    await new Promise((resolve) => setTimeout(resolve, 300));
    await settle(card);
    expect(requests.length).toBeGreaterThan(0);
  });

  it("says so when no date picker shares its collection key", async () => {
    vi.useFakeTimers();
    const { hass } = fakeHass();
    const card = document.createElement(CARD_TYPE) as EcotricityBillCard;
    card.setConfig({ type: `custom:${CARD_TYPE}`, collection_key: "energy_missing" });
    card.hass = hass;
    document.body.append(card);
    await vi.advanceTimersByTimeAsync(11_000);
    await card.updateComplete;
    expect(text(card)).toContain('No energy date picker with collection_key "energy_missing"');
  });

  it("shows this month so far without a collection key", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    // 30 September 2026, 11pm in New Zealand: the period started at midnight on 1 September (NZST).
    vi.setSystemTime(new Date("2026-09-30T10:00:00Z"));
    const { hass, requests } = fakeHass();
    await mount({}, hass);
    expect(requests[0]?.fixed_period.start_time).toBe("2026-08-31T12:00:00.000Z");
  });

  it("moves this month so far on as time passes, into the next billing period", async () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval", "Date"] });
    // 30 September 2026, 11pm in New Zealand: the next billing period starts in an hour.
    vi.setSystemTime(new Date("2026-09-30T10:00:00Z"));
    const { hass, requests } = fakeHass();
    const card = await mount({}, hass);
    expect(requests.at(-1)?.fixed_period.start_time).toBe("2026-08-31T12:00:00.000Z");

    const reads = requests.length;
    await vi.advanceTimersByTimeAsync(60 * 60 * 1000);
    await settle(card);
    expect(requests.length).toBeGreaterThan(reads);
    expect(requests.at(-1)?.fixed_period.start_time).toBe("2026-09-30T11:00:00.000Z");
    expect(requests.at(-1)?.fixed_period.end_time).toBe("2026-09-30T11:00:00.000Z");

    card.remove();
    const stopped = requests.length;
    await vi.advanceTimersByTimeAsync(60 * 60 * 1000);
    expect(requests.length).toBe(stopped);
  });

  it("stops following the range once removed", async () => {
    const collection = new FakeCollection();
    const { hass } = fakeHass({ _energy_bill: collection });
    const card = await mount({ collection_key: "energy_bill" }, hass);
    expect(collection.subscribers).toBe(1);
    card.remove();
    expect(collection.subscribers).toBe(0);
  });

  it("shows the integration's error", async () => {
    const hass: HomeAssistant = {
      connection: {},
      callWS: () => Promise.reject({ code: "not_ready", message: "Pricing hasn't been fetched yet" }),
    };
    const card = await mount({}, hass);
    expect(text(card)).toContain("Pricing hasn't been fetched yet");
  });

  it("waits a while to ask for the bill again after it failed, however often hass changes", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    let asked = 0;
    const failing: HomeAssistant = {
      connection: {},
      callWS: () => {
        asked++;
        return Promise.reject({ code: "not_ready", message: "Pricing hasn't been fetched yet" });
      },
    };
    const card = await mount({}, failing);
    expect(asked).toBe(1);
    for (let i = 0; i < 5; i++) {
      card.hass = { ...failing };
      await settle(card);
    }
    expect(asked).toBe(1);

    vi.setSystemTime(Date.now() + 61_000);
    card.hass = { ...failing };
    await settle(card);
    expect(asked).toBe(2);
  });

  it("leaves out the losses and unit price columns, and who charges each section, when compact", async () => {
    const { hass } = fakeHass({ _energy_bill: new FakeCollection() });
    const card = await mount({ collection_key: "energy_bill", compact: true }, hass);
    expect(card.shadowRoot?.querySelector("table")?.classList.contains("compact")).toBe(true);
    const headings = [...(card.shadowRoot?.querySelectorAll("tr.header th") ?? [])].map((cell) =>
      cell.textContent?.trim(),
    );
    expect(headings).toEqual(["Network Charges", "Energy Charges", "Other Charges", "Total Charges"]);
  });

  it("keeps every row's columns lined up when compact", async () => {
    const { hass } = fakeHass({ _energy_bill: new FakeCollection() });
    const card = await mount({ collection_key: "energy_bill", compact: true }, hass);

    // Every row fills the same columns, counting spans, so the amounts all line up.
    const widths = [...(card.shadowRoot?.querySelectorAll("tr") ?? [])].map((row) =>
      [...row.children].reduce((total, cell) => total + Number(cell.getAttribute("colspan") ?? 1), 0),
    );
    expect(new Set(widths)).toEqual(new Set([6]));
    // Hidden columns keep their cells: only what's in them is hidden, never a cell itself.
    const css = (EcotricityBillCard.styles as { cssText: string }).cssText;
    for (const rule of css.matchAll(/([^{}]+)\{([^}]*)\}/g)) {
      if (/display:\s*none/.test(rule[2] ?? "")) {
        for (const selector of (rule[1] ?? "").split(",")) {
          expect(selector.trim()).not.toMatch(/\btd\.[a-z]+$/);
        }
      }
    }
  });

  it("colours the section headings", async () => {
    const { hass } = fakeHass({ _energy_bill: new FakeCollection() });
    const card = await mount({ collection_key: "energy_bill", header_color: "#336699" }, hass);
    expect(card.style.getPropertyValue("--ecotricity-bill-header-color")).toBe("#336699");
    card.setConfig({ type: `custom:${CARD_TYPE}`, collection_key: "energy_bill" });
    await settle(card);
    expect(card.style.getPropertyValue("--ecotricity-bill-header-color")).toBe("");
  });

  it("starts on the billing period start day without a date picker", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    // 30 September 2026 in New Zealand: the period started at midnight on 15 September (NZST).
    vi.setSystemTime(new Date("2026-09-30T10:00:00Z"));
    const { hass, requests } = fakeHass();
    await mount({ billing_period_start_day: 15 }, hass);
    expect(requests[0]?.fixed_period.start_time).toBe("2026-09-14T12:00:00.000Z");
  });

  it("changes how the bill's shown without reading the statistics again", async () => {
    const { hass, requests, commands } = fakeHass({ _energy_bill: new FakeCollection() });
    const card = await mount({ collection_key: "energy_bill" }, hass);
    const [reads, asked] = [requests.length, commands.length];

    card.setConfig({ type: `custom:${CARD_TYPE}`, collection_key: "energy_bill", compact: true });
    await settle(card);
    expect([requests.length, commands.length]).toEqual([reads, asked]);
    expect(text(card)).not.toContain("Example Lines");

    // A different ICP is a different bill, so it's read again.
    card.setConfig({ type: `custom:${CARD_TYPE}`, collection_key: "energy_bill", icp: "0000654321AB1C2" });
    await settle(card);
    expect(commands.length).toBeGreaterThan(asked);
  });

  it("asks for the new ICP's bill when the ICP changes while the old one's is loading", async () => {
    const { hass: base, commands } = fakeHass({ _energy_bill: new FakeCollection() });
    let release: () => void = () => undefined;
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    let first = true;
    const hass: HomeAssistant = {
      ...base,
      async callWS<T>(message: Record<string, unknown>): Promise<T> {
        if (message.type === "ecotricity_nz/bill" && first) {
          first = false;
          const reply = base.callWS<T>(message);
          await held;
          return reply;
        }
        return base.callWS<T>(message);
      },
    };
    const card = await mount({ collection_key: "energy_bill", icp: "0000123456AB1C2" }, hass);

    card.setConfig({ type: `custom:${CARD_TYPE}`, collection_key: "energy_bill", icp: "0000654321AB1C2" });
    release();
    await settle(card);

    const asked = (type: string) =>
      commands.filter((command) => command.type === type).map((command) => command.icp);
    expect(asked("ecotricity_nz/bill")).toEqual(["0000123456AB1C2", "0000654321AB1C2"]);
    expect(asked("ecotricity_nz/bill_days").every((icp) => icp === "0000654321AB1C2")).toBe(true);
  });

  it.each([
    [{ billing_period_start_day: 0 },"billing_period_start_day must be a whole number from 1 to 28"],
    [{ billing_period_start_day: 31 }, "billing_period_start_day must be a whole number from 1 to 28"],
    [{ billing_period_start_day: 1.5 }, "billing_period_start_day must be a whole number from 1 to 28"],
  ])("rejects an option it can't use: %o", (option, message) => {
    const card = document.createElement(CARD_TYPE) as EcotricityBillCard;
    expect(() => card.setConfig({ type: `custom:${CARD_TYPE}`, ...(option as object) })).toThrow(message);
  });

  it("rejects a collection key the energy date picker can't have", () => {
    const card = document.createElement(CARD_TYPE) as EcotricityBillCard;
    expect(() => card.setConfig({ type: `custom:${CARD_TYPE}`, collection_key: "bill" })).toThrow(
      'collection_key must start with "energy_"',
    );
  });

  it("accepts every option it can use", () => {
    expect(() =>
      validateConfig({ type: `custom:${CARD_TYPE}`, collection_key: "energy_bill", billing_period_start_day: 28 }),
    ).not.toThrow();
    expect(() => validateConfig({ type: `custom:${CARD_TYPE}` })).not.toThrow();
  });

  it("keeps following the date picker after it's moved in the page", async () => {
    // The dashboard detaches and re-attaches cards, such as when its view changes.
    const collection = new FakeCollection();
    const { hass, requests } = fakeHass({ _energy_bill: collection });
    const card = await mount({ collection_key: "energy_bill" }, hass);

    card.remove();
    document.body.append(card);
    await settle(card);
    expect(collection.subscribers).toBe(1);

    collection.setPeriod(new Date("2026-08-31T12:00:00Z"), new Date("2026-09-30T10:59:59.999Z"));
    await settle(card);
    expect(requests.at(-1)?.fixed_period.start_time).toBe("2026-08-31T12:00:00.000Z");
  });

  it("doesn't work the bill out again when only hass changes", async () => {
    const { hass } = fakeHass({ _energy_bill: new FakeCollection() });
    const card = await mount({ collection_key: "energy_bill" }, hass);
    const bill = (card as unknown as { _bill: unknown })._bill;
    expect(bill).toBeDefined();

    card.hass = { ...hass };
    await settle(card);
    expect((card as unknown as { _bill: unknown })._bill).toBe(bill);
  });

  it("is listed in the card picker", () => {
    expect(window.customCards?.some((card) => card.type === CARD_TYPE)).toBe(true);
    expect(EcotricityBillCard.getStubConfig()).toEqual({ type: `custom:${CARD_TYPE}`, collection_key: "energy_bill" });
  });
});
