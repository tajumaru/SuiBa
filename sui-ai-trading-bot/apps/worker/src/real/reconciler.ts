import type {
  HistoryPage,
  RealHistoryEvent,
  RealHistorySource,
  RealIdentity,
} from "./types.ts";
import { RealTradeCapDatabase } from "./database.ts";

type EventSequence = Pick<RealHistoryEvent, "kind" | "eventSequence">;

const hasEffectsAlias = (event: EventSequence) =>
  event.kind === "TX_EFFECTS" &&
  (event.eventSequence === "effects:0" || event.eventSequence === "effects:history");

const canonicalSequence = (event: EventSequence) =>
  hasEffectsAlias(event) ? "effects:history" : event.eventSequence;

const ledgerKey = (event: RealHistoryEvent) =>
  JSON.stringify([event.chain, event.digest, canonicalSequence(event)]);

// キーの並び順に依存しない文字列化（入れ子のキーもそろえる）。
const stableStringify = (value: unknown): string => {
  if (value === null || typeof value !== "object")
    return JSON.stringify(value) ?? "null";
  if (Array.isArray(value))
    return `[${value.map((entry) => stableStringify(entry)).join(",")}]`;
  const entries = Object.entries(value as Record<string, unknown>)
    .filter(([, entry]) => entry !== undefined)
    .sort(([a], [b]) => (a < b ? -1 : 1));
  return `{${entries
    .map(([key, entry]) => `${JSON.stringify(key)}:${stableStringify(entry)}`)
    .join(",")}}`;
};

const contents = (
  { identity, timestampMs, raw, ...event }: RealHistoryEvent,
  other: RealHistoryEvent,
) => {
  if (hasEffectsAlias(event) && hasEffectsAlias(other)) {
    // Sender effects omit the asset and gas metadata supplied by history.
    return stableStringify({
      ...event,
      eventSequence: canonicalSequence(event),
      asset: other.asset === undefined ? undefined : event.asset,
      gasMist: other.gasMist === undefined ? undefined : event.gasMist,
    });
  }
  return stableStringify(event);
};

type Checkpoint = ReturnType<RealTradeCapDatabase["checkpoint"]>;
type Progress = {
  stage: string;
  savedCheckpoint: string | null;
  pageCheckpoint: string | null;
  firstUnmatchedKey: string | null;
};

class ReconciliationError extends Error {
  constructor(
    code: string,
    readonly detail: string,
    readonly recoverable = false,
  ) {
    super(code);
  }
}

export class RealReconciler {
  constructor(
    private readonly db: RealTradeCapDatabase,
    private readonly identity: RealIdentity,
    private readonly source: RealHistorySource,
    private readonly balanceCheck?: () => Promise<boolean>,
  ) {}

  async reconcileAllPages() {
    const run = async (
      trigger?: ReconciliationError,
    ): Promise<{ pages: number; events: number; nextCursor: null }> => {
      const checkpoint = this.db.checkpoint();
      const progress: Progress = {
        stage: "page",
        savedCheckpoint: checkpoint?.checkpoint ?? null,
        pageCheckpoint: null,
        firstUnmatchedKey: null,
      };
      try {
        return await this.reconcilePass(
          checkpoint,
          trigger !== undefined,
          progress,
        );
      } catch (error) {
        console.error(
          `REAL_RECONCILIATION_PROGRESS ${JSON.stringify(progress)}`,
        );
        if (error instanceof ReconciliationError) {
          if (!trigger && error.recoverable) {
            const result = await run(error);
            console.info(
              `REAL_RECONCILIATION_RECOVERED ${JSON.stringify({
                reason: error.message,
                savedCheckpoint: progress.savedCheckpoint,
                pageCheckpoint: progress.pageCheckpoint,
              })}`,
            );
            return result;
          }
          this.db.latch(this.identity, error.message, error.detail);
        } else if (trigger) {
          const reason = error instanceof Error ? error.message : String(error);
          this.db.latch(
            this.identity,
            trigger.message,
            `${trigger.detail}:${reason}`,
          );
        }
        throw error;
      }
    };
    return run();
  }

  private async reconcilePass(
    checkpoint: Checkpoint,
    recovering: boolean,
    progress: Progress,
  ) {
    let cursor = recovering ? null : (checkpoint?.cursor ?? null);
    const cursors = new Set([cursor]);
    const drifted = new Set<string>();
    const seen = new Map<string, RealHistoryEvent>();
    let pages = 0;
    let previousPage: HistoryPage | undefined;

    const regression = (key: string | null, recoverable: boolean) => {
      progress.firstUnmatchedKey = key;
      return new ReconciliationError(
        "REAL_CHECKPOINT_REGRESSION",
        `${progress.savedCheckpoint}:${progress.pageCheckpoint}:${key ?? "order"}`,
        recoverable,
      );
    };

    const checkHash = (page: HistoryPage, saved: Checkpoint) => {
      if (
        saved &&
        page.checkpoint === saved.checkpoint &&
        page.checkpointHash !== saved.checkpointHash
      ) {
        throw new ReconciliationError(
          "REAL_CHECKPOINT_HASH_MISMATCH",
          `${saved.checkpointHash}:${page.checkpointHash}`,
        );
      }
    };

    for (;;) {
      progress.stage = "page";
      progress.pageCheckpoint = null;
      const page = await this.source.page(cursor);
      const saved = this.db.checkpoint();
      progress.savedCheckpoint = saved?.checkpoint ?? null;
      progress.pageCheckpoint = page.checkpoint;
      progress.stage = "validatePage";
      checkHash(page, saved);
      checkHash(page, checkpoint);
      if (previousPage) {
        checkHash(page, pageCheckpoint(previousPage));
        if (BigInt(page.checkpoint) < BigInt(previousPage.checkpoint))
          throw regression(null, true);
      }

      const ledger = new Map(
        this.db.allLedgerEvents().map((event) => [ledgerKey(event), event]),
      );
      let firstNewKey: string | null = null;
      for (const event of page.events) {
        const key = ledgerKey(event);
        const applied = ledger.get(key);
        const prior = applied ?? seen.get(key);
        if (prior && contents(event, prior) !== contents(prior, event))
          throw regression(key, false);
        if (!applied) firstNewKey ??= key;
        if (
          applied &&
          !drifted.has(key) &&
          stableStringify(event) !== stableStringify(applied)
        ) {
          console.info(`REAL_LEDGER_EVENT_DRIFT ${key}`);
          drifted.add(key);
        }
        if (!seen.has(key)) seen.set(key, event);
      }
      if (
        !recovering &&
        saved &&
        BigInt(page.checkpoint) < BigInt(saved.checkpoint) &&
        (firstNewKey !== null || page.events.length === 0)
      )
        throw regression(firstNewKey, true);

      pages++;
      if (page.nextCursor === null) {
        for (const [key, event] of seen) {
          const applied = ledger.get(key);
          if (applied && contents(event, applied) !== contents(applied, event))
            throw regression(key, false);
        }
        if (recovering) {
          progress.stage = "verifyRecovery";
          const anchors = new Set([checkpoint?.checkpoint, saved?.checkpoint]);
          anchors.delete(undefined);
          const verified = new Set<string>();
          for (const [key, applied] of ledger) {
            if (!anchors.has(applied.checkpoint)) continue;
            if (!seen.has(key)) throw regression(key, false);
            verified.add(applied.checkpoint);
          }
          if (verified.size !== anchors.size) throw regression(null, false);
          if (saved && BigInt(page.checkpoint) < BigInt(saved.checkpoint))
            throw regression(null, false);
        }

        // Keep an interrupted page scan from committing any ledger or cursor changes.
        progress.stage = "applyLedger";
        const newEvents = [...seen]
          .filter(([key]) => !ledger.has(key))
          .map(([, event]) => event);
        const before = this.db.ledgerCount();
        if (newEvents.length > 0) this.db.applyPage(this.identity, newEvents);
        const events = this.db.ledgerCount() - before;

        progress.stage = "reflectTrades";
        let tradeFillsSeen = 0;
        let newlyReflected = 0;
        const unmatched = new Map<
          string,
          { digest: string; clientOrderId: string | null }
        >();
        for (const event of seen.values()) {
          if (event.kind !== "TRADE_FILL") continue;
          tradeFillsSeen++;
          const result = this.db.markTradeReflected(this.identity, event);
          if (result === "reflected") newlyReflected++;
          if (result === "unmatched") {
            const entry = {
              digest: event.digest,
              clientOrderId: event.clientOrderId ?? null,
            };
            unmatched.set(JSON.stringify(entry), entry);
          }
        }

        progress.stage = "submissionStatus";
        for (const submission of this.db.nonTerminalSubmissions(
          this.identity,
        )) {
          let status;
          try {
            status = await this.source.submissionStatus?.(submission.digest);
          } catch (error) {
            console.error(
              `REAL_SUBMISSION_STATUS_FAILED ${JSON.stringify({
                digest: submission.digest,
                reason: error instanceof Error ? error.message : String(error),
              })}`,
            );
            continue;
          }
          if (status) this.db.markSubmission(submission.digest, status);
        }

        progress.stage = "balanceCheck";
        if (this.balanceCheck) {
          const checkedAfter = Date.now();
          if (await this.balanceCheck())
            this.db.markTerminalReflected(this.identity, checkedAfter);
        }

        progress.stage = "saveCheckpoint";
        const latest = this.db.advanceReconciliationCheckpoint(
          pageCheckpoint(page),
        );
        progress.savedCheckpoint = latest?.checkpoint ?? null;
        checkHash(page, latest);
        console.info(
          `REAL_RECONCILIATION_SUMMARY ${JSON.stringify({
            tradeFillsSeen,
            newlyReflected,
            unmatched: [...unmatched.values()],
          })}`,
        );
        return { pages, events, nextCursor: null as null };
      }

      if (cursors.has(page.nextCursor)) {
        progress.stage = "advanceCursor";
        throw new ReconciliationError(
          "REAL_RECONCILIATION_CURSOR_STALLED",
          `${progress.savedCheckpoint}:${page.checkpoint}:${page.nextCursor}`,
          true,
        );
      }
      previousPage = page;
      cursors.add(page.nextCursor);
      cursor = page.nextCursor;
    }
  }
}

function pageCheckpoint({
  nextCursor,
  checkpoint,
  checkpointHash,
}: HistoryPage) {
  return { cursor: nextCursor, checkpoint, checkpointHash };
}
