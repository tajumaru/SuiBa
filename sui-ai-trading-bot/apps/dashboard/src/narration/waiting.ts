import type { OperationsSnapshot } from "../operationsTypes.ts";
import { metEntryConditions, watchRatio } from "./decision.ts";
import {
  freshDecision,
  type EntryDraft,
  type NarrationState,
  type WaitingState,
  type WatchTarget,
} from "./state.ts";
import {
  approachWatchText,
  declareWatchText,
  WATCH_APPROACH_RATIO,
  watchEligible,
} from "./watch.ts";

type Decision = NonNullable<OperationsSnapshot["decision"]>;
const LONG_WAIT_MS = 8 * 60 * 60 * 1000;

export function buySignalAt(
  previous: number | null,
  dec: OperationsSnapshot["decision"],
  now: number,
): number | null {
  if (
    dec?.action === "BUY" &&
    dec.evaluatedAt <= now &&
    (previous == null || dec.evaluatedAt > previous)
  )
    return dec.evaluatedAt;
  return previous;
}

export function waitingStateOf(
  dec: OperationsSnapshot["decision"],
  watch: WatchTarget | null,
  lastBuySignalAt: number | null,
  now: number,
  previous?: Pick<NarrationState, "waitingState" | "lastDecisionAt">,
): WaitingState | null {
  if (!dec || dec.evaluatedAt > now || !watchEligible(dec)) return null;
  const fresh = freshDecision(dec, now);
  if (metEntryConditions(dec) === 2) {
    return fresh ||
      (previous?.waitingState === "oneLeft" &&
        previous.lastDecisionAt === dec.evaluatedAt)
      ? "oneLeft"
      : null;
  }
  if (!fresh) return null;
  if (
    watch &&
    !dec.conditions[watch.key] &&
    watch.declaredDistance > 0 &&
    watchRatio(watch, dec) <= WATCH_APPROACH_RATIO
  )
    return "approaching";
  return lastBuySignalAt != null && now - lastBuySignalAt >= LONG_WAIT_MS
    ? "long"
    : "quiet";
}

export function narrateWaitingChange(
  waiting: WaitingState | null,
  dec: Decision,
  watch: WatchTarget | null,
  now: number,
  cycleDrafts: readonly EntryDraft[],
): EntryDraft | null {
  if (waiting == null) return null;
  if (waiting === "oneLeft" && cycleDrafts.some(({ kind }) => kind === "reach"))
    return null;

  let text: string;
  switch (waiting) {
    case "oneLeft":
      text = "あとひとつ。買いの条件が近づいてきたよ";
      break;
    case "approaching":
      text = watch
        ? approachWatchText(watch.key, dec)
        : "買いの条件が近づいてきたよ";
      break;
    case "quiet":
      text = watch ? declareWatchText(watch.key, dec) : "もう少し様子を見るね";
      break;
    case "long":
      text = "買いの合図から8時間。引き続き様子を見てるね";
      break;
  }
  if (cycleDrafts.some((draft) => draft.text === text)) return null;
  return { kind: "cycle", at: now, text };
}
