import type { AgentPose, NarrationEntry, NarrationState } from "./state.ts";
import type { OperationsSnapshot } from "../operationsTypes.ts";
import type { BotVital } from "../botVital.ts";
import { DECISION_FRESH_MS, freshDecision } from "./state.ts";
import { metEntryConditions } from "./decision.ts";
import { waitingStateOf } from "./waiting.ts";

/**
 * The character's pose, derived from the vital state and the feed:
 * - stopped / safety-stopped -> sleep (the narration stops too)
 * - state unknown -> normal (nothing is confirmed, so the agent
 *   neither works at the laptop nor celebrates)
 * - running but degraded / recovering -> laptop (awake and watching
 *   at the desk, but an abnormal-but-awake bot does not celebrate)
 * - the newest entry is a recorded fill -> pointSmile
 * - an upward spike alert fired on the current cycle -> point (a
 *   downward or volume-only alert never celebrates)
 * - a standing buy line -> buyLine
 * - a fresh buy signal, one condition left, or an approaching watch -> point
 * - a recent watch hit -> pointSmile
 * - prolonged quiet waiting -> normal
 * - otherwise -> laptop
 */
export type PointSmileCause = "trade" | "hit" | null;

export function agentPoseDetails(
  state: NarrationState,
  d: OperationsSnapshot,
  vital: BotVital,
  now = Date.now(),
): { pose: AgentPose; pointSmileCause: PointSmileCause } {
  const result = (pose: AgentPose, pointSmileCause: PointSmileCause = null) => ({
    pose,
    pointSmileCause,
  });
  if (vital.state === "sleeping" || vital.state === "flatlined")
    return result("sleep");
  if (vital.state === "unknown") return result("normal");
  if (vital.state === "weak") return result("laptop");
  if (vital.state !== "alive") return result("normal");
  const latest = state.entries.at(-1);
  if (
    latest?.kind === "trade" &&
    now >= latest.at &&
    now - latest.at <= DECISION_FRESH_MS
  )
    return result("pointSmile", "trade");
  const dec = d.decision;
  const fresh = dec != null && freshDecision(dec, now);
  if (fresh) {
    // Safety states have already returned above, so an upward spike
    // alert on this very cycle may celebrate — and only upward: a
    // plunge or a bare volume spike keeps the laptop pose.
    if (
      state.lastAlert?.direction === "up" &&
      state.lastAlert.at === dec.evaluatedAt
    )
      return result("point");
  }
  // A standing buy-run line turns the character blue — the roaring
  // crowd artwork — for as long as the line stands. The line only
  // stands while RSI is the last missing piece, which means the
  // other two conditions are met by construction: the met-count
  // pointing below would claim every fresh cycle and the blue
  // would never show. So the line ranks above the persistent
  // pointing (the blue artwork points too), and below only a
  // recorded fill and an upward spike.
  if (state.priceLine != null) return result("buyLine");
  const waiting = waitingStateOf(dec, state.watch, state.lastBuySignalAt, now, state);
  if (waiting === "oneLeft" || waiting === "approaching") return result("point");
  if (waiting == null && fresh) {
    if (dec.action === "BUY") return result("point");
    const met = metEntryConditions(dec);
    if (met >= 2) return result("point");
    if (met >= 1 && state.priceRising) return result("point");
  }
  // A watch hit told on a recent cycle flashes the smug smile while
  // it is fresh — but only when the decision itself claims no
  // pointing pose: a hit that leaves two conditions met still
  // points at what remains. (The hit line sits a few entries back
  // by now, framed by the cycle's own narration, so the pose keys
  // off the recorded hit time, like the alert linkage above.)
  if (
    state.lastHitAt != null &&
    now >= state.lastHitAt &&
    now - state.lastHitAt <= DECISION_FRESH_MS
  )
    return result("pointSmile", "hit");
  return result(waiting === "long" ? "normal" : "laptop");
}

export function agentPose(
  state: NarrationState,
  d: OperationsSnapshot,
  vital: BotVital,
  now = Date.now(),
): AgentPose {
  return agentPoseDetails(state, d, vital, now).pose;
}

/** How long a buy celebration lasts (avatar, pill, ticker glow). */
export const BUY_CELEBRATION_MS = 4000;

/**
 * A buy entry only celebrates when it is fresh news: an entry whose
 * recorded time sits far from the moment the feed picked it up is
 * history catching up (a stale display resuming, a backlog
 * draining), not a fill that just happened.
 */
export const CELEBRATION_FRESH_MS = 120_000;

/** A recorded PAPER buy fill (a sell fill is not a celebration). */
export function isBuyTradeEntry(entry: NarrationEntry): boolean {
  return entry.kind === "trade" && entry.side === "BUY";
}

/**
 * The newest buy fill `next` gained over `prev`, or null when the
 * advance added none. Entries are matched by id, so re-rendering
 * the same state — or the session's first advance, whose entries
 * are the recorded history — can never produce a hit: the caller
 * only consults this for advances after the feed initialised.
 */
export function findNewBuyEntry(
  prev: NarrationEntry[],
  next: NarrationEntry[],
): NarrationEntry | null {
  const known = new Set(prev.map((e) => e.id));
  let hit: NarrationEntry | null = null;
  for (const entry of next) {
    if (!known.has(entry.id) && isBuyTradeEntry(entry)) hit = entry;
  }
  return hit;
}

/** Whether the celebration window that opened at `startedAt` is
 * still open at `now`. */
export function buyCelebrationActive(
  startedAt: number | null,
  now: number,
): boolean {
  return (
    startedAt != null &&
    now >= startedAt &&
    now - startedAt < BUY_CELEBRATION_MS
  );
}
