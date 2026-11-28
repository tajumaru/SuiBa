import { z } from "zod";
import {
  emptyNarrationState,
  emptyWatchKindStats,
  MAX_CHAT_ENTRIES,
  MAX_NARRATION_ENTRIES,
  type NarrationState,
} from "./agentNarration.ts";

const KEY = "suiba.narration.v1";
type StorageAccess = Pick<Storage, "getItem" | "setItem">;
const number = z.number().finite();
const nullableNumber = number.nullable();
const condition = z.enum(["emaUp", "rsiRecovery", "histogramImproving"]);
const trail = z.object({
  evaluatedAt: number,
  price: number,
  ema20: number,
  ema50: number,
  rsi: number,
  histogram: number,
  atr: number,
  oversold: number,
  emaUp: z.boolean(),
  emaGapShrinking: z.boolean(),
  rsiRecovery: z.boolean(),
  histogramImproving: z.boolean(),
  hasPosition: z.boolean(),
  rsiLinePrice: nullableNumber,
});
export const narrationStateSchema: z.ZodType<NarrationState> = z.object({
  lastBossStartAt: nullableNumber.default(null),
  lastBossEndAt: nullableNumber.default(null),
  entries: z
    .array(
      z.object({
        id: z.string(),
        at: number,
        kind: z.enum([
          "cycle",
          "trade",
          "rejection",
          "levelUp",
          "bossStart",
          "bossEnd",
          "stop",
          "start",
          "warning",
          "recovery",
          "nearMiss",
          "watchHit",
          "reach",
          "superReach",
          "priceLine",
          "priceLineReached",
          "sellLine",
          "sellLineCrossing",
          "review",
          "alert",
          "sleepTalk",
          "chatUser",
          "chatReply",
          "chatPrompt",
          "epoch",
          "monthlyReport",
          "btc",
          "forecastCall",
          "forecastHit",
          "forecastMiss",
          "forecastTouch",
          "forecastTouchNear",
          "bookWall",
          "forecastCalib",
          "memory",
          "greeting",
          "status",
        ]),
        text: z.string(),
        side: z.enum(["BUY", "SELL"]).optional(),
        topic: z.string().optional(),
        promptChip: z.string().optional(),
        forecastOrigin: number.optional(),
        skill: z.literal("shield").optional(),
        sellLineSide: z.enum(["tp", "sl"]).optional(),
      }),
    )
    .max(MAX_NARRATION_ENTRIES + MAX_CHAT_ENTRIES),
  nextEntryId: number.int().nonnegative(),
  priceRising: z.boolean(),
  priceHistory: z.array(number),
  alertCooldown: number,
  lastAlert: z
    .object({ at: number, direction: z.enum(["up", "down", "volume"]) })
    .nullable(),
  lastHitAt: nullableNumber,
  lastNearMiss: z
    .object({ key: condition, closestDistance: number })
    .nullable(),
  sleepingSince: nullableNumber,
  lastSleepTalkAt: nullableNumber,
  lastSleepTalkText: z.string().nullable(),
  watch: z
    .object({
      key: condition,
      declaredDistance: number,
      called: z.boolean(),
      closestDistance: number,
    })
    .nullable(),
  // Stored states from before the reach escalation existed parse
  // with the defaults instead of being thrown away.
  reach: z
    .object({ key: condition, stage: z.enum(["reach", "super"]) })
    .nullable()
    .default(null),
  hitStreak: number.default(0),
  priceLine: z
    .object({ price: number, reached: z.boolean(), murmured: z.boolean() })
    .nullable(),
  // Stored states from before the sell lines existed parse with
  // the default instead of being thrown away.
  sellLines: z
    .object({ tp: number, sl: number })
    .nullable()
    .default(null),
  sellLineCrossingState: z
    .record(z.enum(["tp", "sl"]), z.object({
      present: z.boolean(),
      absentSince: nullableNumber,
      lastCalledAt: nullableNumber,
    }))
    .default({
      tp: { present: false, absentSince: null, lastCalledAt: null },
      sl: { present: false, absentSince: null, lastCalledAt: null },
    }),
  watchScore: z.object({
    declared: number,
    hits: number,
    misses: number,
    unreviewed: number,
  }),
  // Stored states from before the per-kind stats existed parse
  // with the default instead of being thrown away.
  watchKindStats: z
    .object({
      emaUp: z.object({ hits: number, misses: number }),
      rsiRecovery: z.object({ hits: number, misses: number }),
      histogramImproving: z.object({ hits: number, misses: number }),
    })
    .default(emptyWatchKindStats()),
  sessionStartPrice: nullableNumber,
  seen: z.array(z.string()).max(200),
  retiredEventThrough: nullableNumber,
  retiredCandidateThrough: nullableNumber,
  pendingCandidateIds: z.array(z.string()).max(50),
  lastBuySignalAt: nullableNumber.default(null),
  waitingState: z.enum(["oneLeft", "approaching", "quiet", "long"]).nullable().default(null),
  lastDecisionAt: nullableNumber,
  prevDecisionPrice: nullableNumber,
  lastTrail: trail.nullable(),
  prevTrail: trail.nullable(),
  lastConnectivity: z.string().nullable(),
  lastStatus: z.string().nullable(),
  initialized: z.boolean(),
  // Stored states from before the monthly report existed parse
  // with the defaults instead of being thrown away.
  monthly: z
    .record(
      z.string(),
      z.object({
        declared: number,
        hits: number,
        misses: number,
        nearMisses: number,
        stops: number,
        stopReasons: z.record(z.string(), number),
        fillsBuy: number,
        fillsSell: number,
      }),
    )
    .default({}),
  monthlyFinalised: z.string().nullable().default(null),
  lastBtcMutter: z
    .object({ at: number, direction: z.enum(["up", "down"]) })
    .nullable()
    .default(null),
  bookWalls: z
    .array(
      z.object({
        side: z.enum(["bid", "ask"]),
        price: number,
        qty: number,
        multiple: number,
        sinceAt: number,
        announced: z.boolean(),
      }),
    )
    .default([]),
  bookAt: number.nullable().default(null),
  bookAdopted: z.boolean().default(false),
  lastBookEntryAt: number.nullable().default(null),
  bookWallCooldowns: z.record(z.string(), number).default({}),
  forecastDeclared: z.record(z.string(), number).default({}),
  forecastSettled: z.record(z.string(), z.boolean()).default({}),
  forecastTouchSettled: z.record(z.string(), z.boolean()).default({}),
  lastForecastCallAt: number.nullable().default(null),
  lastCalibScoredAt: number.default(0),
  forecastCalibEventIds: z.array(z.string()).default([]),
  memoryCooldowns: z.record(z.string(), number).default({}),
  // The rollout time defaults at restore time, so every entry in a legacy
  // save predates the feature and remains visible. Both inputs are optional
  // for states written before the memory seal existed.
  memorySealEnabledAt: number.default(() => Date.now()),
  openedMemorySealIds: z.array(z.string()).max(200).default([]),
});

// Resolve storage inside the try: browsers may deny even the localStorage getter.
/** Narration is stored per pair: SUI keeps the original key (so
 * existing histories carry over untouched), other pairs get
 * their own key and start fresh — a pair switch must never mix
 * one market's feed, scoreboard or chat memory into another's. */
function keyFor(scope: string): string {
  return scope === "SUI" ? KEY : `${KEY}:${scope}`;
}

export function restoreNarration(
  storage?: StorageAccess,
  scope = "SUI",
): NarrationState {
  try {
    const raw = (storage ?? window.localStorage).getItem(keyFor(scope));
    if (!raw || raw.length > 500_000) return emptyNarrationState();
    const result = narrationStateSchema.safeParse(JSON.parse(raw));
    return result.success ? result.data : emptyNarrationState();
  } catch {
    return emptyNarrationState();
  }
}

export function persistNarration(
  state: NarrationState,
  storage?: StorageAccess,
  scope = "SUI",
): void {
  try {
    (storage ?? window.localStorage).setItem(
      keyFor(scope),
      JSON.stringify(state),
    );
  } catch {
    // Storage restrictions or a full quota must not interrupt live narration.
  }
}
