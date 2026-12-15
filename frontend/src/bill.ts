/**
 * Works out a bill from the integration's statistics, laid out like Ecotricity's own.
 *
 * Nothing here touches the DOM or Home Assistant, so it can be tested on its own. Amounts are in
 * dollars, and keep their sign: a credit is negative. Like Ecotricity's bill, lines exclude GST,
 * and GST is added once at the end, on the total: export credits included while export carries
 * GST, which from 2027 it only does for GST-registered customers.
 */

/** A section of the bill, in the order it lists them. */
export type SectionKind = "network" | "energy" | "other";

/** What a line charges for. */
type LineKind = "daily" | "usage" | "levy";

/** One line of the bill, as the `ecotricity_nz/bill` websocket command describes it. */
export interface LayoutLine {
  key: string;
  kind: LineKind;
  /** For a daily charge or levy, which one; for usage, the side: "import" or "export". */
  part: string;
  /** For usage, the period's key, as the integration's period sensors have it. */
  period: string | null;
  /** The period's name for usage; otherwise the plan's description, for what has no name here. */
  name: string;
  statistic_id: string;
  /** The kWh it's charged on, or null for a daily charge. */
  usage_statistic_id: string | null;
  /** Whether it's charged on the kWh plus line losses, as Ecotricity's import and export are. */
  losses: boolean;
}

/** The bill's layout, from the `ecotricity_nz/bill` websocket command. */
export interface BillLayout {
  icp: string;
  network_name: string;
  /** The consumption loss factor, for import. */
  loss_factor: number;
  /** The generation loss factor, for export. */
  export_loss_factor: number;
  sections: { section: SectionKind; lines: LayoutLine[] }[];
  /** The GST rate charged on the total, such as 0.15. */
  gst_rate: number;
  /**
   * The ranges whose export was costed without GST (ISO times, with a null `end` while one
   * carries on): from 2027, the hours costed while the customer wasn't GST registered.
   */
  untaxed_export: { start: string; end: string | null }[];
  /**
   * The Energy dashboard's totals, including GST, which cost every hour whatever plan costed
   * it: what's charged, and what's credited for export (positive for a credit).
   */
  totals: { cost: string; compensation: string };
}

/** Each statistic's change over the bill's range, null where it has no data. */
export type Changes = ReadonlyMap<string, number | null>;

interface BillLine {
  label: string;
  /** What it's charged on: kWh used, or days, or null for earlier plans. Losses are on top. */
  quantity: number | null;
  unit: "kWh" | "days" | null;
  /** kWh of line losses charged on top of the quantity, or null where there are none. */
  losses: number | null;
  /** The average rate over the range, in dollars excluding GST, or null with nothing to charge on. */
  rate: number | null;
  amount: number;
}

export interface BillSection {
  kind: SectionKind;
  lines: BillLine[];
  total: number;
}

export interface Bill {
  sections: BillSection[];
  /** Every line added up, excluding GST. */
  charges: number;
  /**
   * GST on the total, export credits included where export carried GST, so a credit can have
   * negative GST.
   */
  gst: number;
  /** What the bill comes to, including GST. */
  total: number;
}

/** Period names, the same as the integration's period sensors show. */
const PERIOD_NAMES: Record<string, string> = {
  anytime: "Anytime",
  peak: "Peak",
  off_peak: "Off-peak",
  shoulder: "Shoulder",
  shoulder_peak: "Shoulder peak",
  super_off_peak: "Super off-peak",
  weekend: "Weekend",
};

const SIDE_NAMES: Record<string, string> = { import: "Import", export: "Export" };

/**
 * Daily charge items by who charges them, as the integration splits the daily charge. The
 * network's is the only daily charge in its section, so it needs no name.
 */
const DAILY_NAMES: Record<string, string> = {
  metering: "Metering",
  supplier: "Ecotricity",
};
const NETWORK_DAILY = "network";

const LEVY_NAMES: Record<string, string> = { ea_levy: "Electricity Authority (EA) Levy" };

/**
 * Name a line the same way whatever the network calls its rates: "Import - Off-peak Usage",
 * "Daily Charges - Ecotricity", "Electricity Authority (EA) Levy". Anything without a name of its
 * own here keeps the integration's (for a period) or the plan's.
 */
export function lineLabel(line: LayoutLine): string {
  switch (line.kind) {
    case "daily":
      if (line.part === NETWORK_DAILY) {
        return "Daily Charges";
      }
      return `Daily Charges - ${DAILY_NAMES[line.part] ?? line.name}`;
    case "levy":
      return LEVY_NAMES[line.part] ?? line.name;
    case "usage": {
      const period = (line.period && PERIOD_NAMES[line.period]) || line.name;
      return `${SIDE_NAMES[line.part] ?? line.part} - ${period} Usage`;
    }
  }
}

const HOUR_MS = 3_600_000;

/**
 * Return a range widened to whole hours, for asking the recorder about it.
 *
 * The integration's statistics are hourly, and the recorder reads any part of an hour at either
 * end of a range from 5-minute statistics, which they don't have, so that part would count as
 * nothing. The energy date picker ends a day at 23:59:59.999, which would lose its last hour.
 */
export function wholeHours(start: Date, end: Date): { start: Date; end: Date } {
  return {
    start: new Date(Math.floor(start.getTime() / HOUR_MS) * HOUR_MS),
    end: new Date(Math.ceil(end.getTime() / HOUR_MS) * HOUR_MS),
  };
}

/** Return every statistic a bill needs, each once. */
export function statisticIds(layout: BillLayout): string[] {
  const ids = new Set<string>([layout.totals.cost, layout.totals.compensation]);
  for (const section of layout.sections) {
    for (const line of section.lines) {
      ids.add(line.statistic_id);
      if (line.usage_statistic_id) {
        ids.add(line.usage_statistic_id);
      }
    }
  }
  return [...ids];
}

/** How to work out the bill, and which parts of it to show. */
interface BillOptions {
  /** Whether to list the plan's lines that charged nothing in the range, too. */
  showEmptyLines?: boolean;
  /**
   * The export compensation over the parts of the range where export carried no GST
   * (`untaxedExportRanges`), or null or left out where there's none.
   */
  untaxedCompensation?: number | null;
}

/**
 * Return the parts of a range where export carried no GST, in order, or none if it all did.
 *
 * The compensation statistic has no GST to take off there, so the bill asks for it apart.
 */
export function untaxedExportRanges(layout: BillLayout, start: Date, end: Date): { start: Date; end: Date }[] {
  const ranges: { start: Date; end: Date }[] = [];
  for (const range of layout.untaxed_export) {
    const from = Math.max(start.getTime(), new Date(range.start).getTime());
    const to = range.end === null ? end.getTime() : Math.min(end.getTime(), new Date(range.end).getTime());
    if (from < to) {
      ranges.push({ start: new Date(from), end: new Date(to) });
    }
  }
  return ranges;
}

/**
 * Work out the bill from each statistic's change over the range.
 *
 * `days` is how many days of daily charges the range holds (`ecotricity_nz/bill_days`): only
 * days whose usage has been imported are charged, so it can be fewer than the range spans.
 */
export function buildBill(layout: BillLayout, changes: Changes, days: number, options: BillOptions = {}): Bill {
  const value = (id: string | null): number => (id ? changes.get(id) ?? 0 : 0);
  const sections: BillSection[] = [];
  for (const section of layout.sections) {
    const lines: BillLine[] = [];
    for (const line of section.lines) {
      const amount = value(line.statistic_id);
      if (line.usage_statistic_id === null) {
        if (amount || options.showEmptyLines) {
          const rate = days && amount ? amount / days : null;
          lines.push({ label: lineLabel(line), quantity: days, unit: "days", losses: null, rate, amount });
        }
        continue;
      }
      const usage = value(line.usage_statistic_id);
      if (!amount && !usage && !options.showEmptyLines) {
        continue;
      }
      const factor = line.part === "export" ? layout.export_loss_factor : layout.loss_factor;
      const losses = line.losses && factor !== 1 ? usage * (factor - 1) : null;
      const charged = usage + (losses ?? 0);
      lines.push({
        label: lineLabel(line),
        quantity: usage,
        unit: "kWh",
        losses,
        rate: charged ? amount / charged : null,
        amount,
      });
    }
    if (lines.length) {
      sections.push({ kind: section.section, lines, total: sum(lines.map((line) => line.amount)) });
    }
  }
  const lined = sum(sections.map((section) => section.total));
  const billed = billedCharges(layout, changes, options.untaxedCompensation ?? 0);
  const charges = billed?.charges ?? lined;
  // The lines are the current plan's, so what an earlier plan charged in the range has none.
  const earlier = charges - lined;
  if (Math.abs(earlier) >= HALF_CENT) {
    const line: BillLine = {
      label: "Earlier Plans",
      quantity: null,
      unit: null,
      losses: null,
      rate: null,
      amount: earlier,
    };
    const other = sections.find((section) => section.kind === "other");
    if (other) {
      other.lines.push(line);
      other.total += earlier;
    } else {
      sections.push({ kind: "other", lines: [line], total: earlier });
    }
  }
  const total = billed?.total ?? charges * (1 + layout.gst_rate);
  return { sections, charges, gst: total - charges, total };
}

/** Less than this rounds to nothing on the bill. */
const HALF_CENT = 0.005;

/**
 * Return what the range was charged excluding and including GST, from the totals, or null
 * without them. `untaxed` is the compensation where export carried no GST, which has none to take
 * off.
 */
function billedCharges(
  layout: BillLayout,
  changes: Changes,
  untaxed: number,
): { charges: number; total: number } | null {
  const cost = changes.get(layout.totals.cost);
  const compensation = changes.get(layout.totals.compensation);
  if ((cost ?? null) === null && (compensation ?? null) === null) {
    return null;
  }
  const taxed = (compensation ?? 0) - untaxed;
  return {
    charges: ((cost ?? 0) - taxed) / (1 + layout.gst_rate) - untaxed,
    total: (cost ?? 0) - (compensation ?? 0),
  };
}

/** The integration's statistics and daily charges run on New Zealand days, wherever the browser is. */
export const TIME_ZONE = "Pacific/Auckland";

/**
 * Return when the billing period containing `now` started, for a bill that starts on `day` of
 * each month (1 to 28, so every month has it), at midnight in New Zealand.
 */
export function billingPeriodStart(now: Date, day: number): Date {
  const today = zonedDate(now);
  let start = zonedMidnight(today.year, today.month, day);
  if (start.getTime() > now.getTime()) {
    start = zonedMidnight(today.year, today.month - 1, day);
  }
  return start;
}

/** Return the year, month (0 to 11) and day an instant falls on in New Zealand. */
function zonedDate(instant: Date): { year: number; month: number; day: number } {
  const parts = zonedParts(instant);
  return { year: parts.year, month: parts.month - 1, day: parts.day };
}

/** Return the instant New Zealand's midnight starts a day; the month can be out of range. */
function zonedMidnight(year: number, month: number, day: number): Date {
  // Clocks there never change at midnight, so the offset an hour either side of it is its own.
  const wall = Date.UTC(year, month, day);
  let instant = wall - zoneOffset(new Date(wall));
  instant = wall - zoneOffset(new Date(instant));
  return new Date(instant);
}

/** Return how far New Zealand's clocks are ahead of UTC at an instant, in milliseconds. */
function zoneOffset(instant: Date): number {
  const parts = zonedParts(instant);
  const wall = Date.UTC(parts.year, parts.month - 1, parts.day, parts.hour, parts.minute, parts.second);
  return wall - Math.floor(instant.getTime() / 1000) * 1000;
}

const ZONE_FORMAT = new Intl.DateTimeFormat("en-NZ", {
  timeZone: TIME_ZONE,
  hourCycle: "h23",
  year: "numeric",
  month: "numeric",
  day: "numeric",
  hour: "numeric",
  minute: "numeric",
  second: "numeric",
});

function zonedParts(instant: Date): Record<"year" | "month" | "day" | "hour" | "minute" | "second", number> {
  const parts = Object.fromEntries(
    ZONE_FORMAT.formatToParts(instant)
      .filter((part) => part.type !== "literal")
      .map((part) => [part.type, Number(part.value)]),
  );
  return {
    year: parts.year ?? 0,
    month: parts.month ?? 1,
    day: parts.day ?? 1,
    hour: parts.hour ?? 0,
    minute: parts.minute ?? 0,
    second: parts.second ?? 0,
  };
}

function sum(values: number[]): number {
  return values.reduce((total, value) => total + value, 0);
}

/** Show an amount the way the bill does: "$1.39", or "($0.45)" for a credit. */
export function formatAmount(amount: number): string {
  const text = `$${Math.abs(amount).toFixed(2)}`;
  return isCredit(amount, text) ? `(${text})` : text;
}

/** Show a rate in dollars the way the bill does: up to four places, "(0.21)" for a credit. */
export function formatRate(rate: number): string {
  const text = trimZeros(Math.abs(rate).toFixed(4));
  return isCredit(rate, text) ? `(${text})` : text;
}

/** Show a quantity: kWh to two places, days whole unless a day was only partly charged. */
export function formatQuantity(quantity: number, unit: "kWh" | "days"): string {
  if (unit === "days") {
    return String(Math.round(quantity * 100) / 100);
  }
  return quantity.toFixed(2);
}

/** Whether an amount shows as a credit, once rounded to `shown`: one that rounds to nothing doesn't. */
function isCredit(amount: number, shown: string): boolean {
  return amount < 0 && /[1-9]/.test(shown);
}

/** Drop trailing zeros past two decimal places: 0.1800 is 0.18, 0.0251 stays. */
function trimZeros(text: string): string {
  return text.replace(/(\.\d\d\d*?)0+$/, "$1");
}
