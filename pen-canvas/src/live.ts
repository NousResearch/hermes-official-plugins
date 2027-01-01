// The window's one live canvas, and the rule that keeps a user's edits: switching to another canvas or
// putting the tab away saves the live one first, and a save that fails leaves it live and open (the
// error says so; doing the same thing again retries). Switches and closes run one at a time, so two
// overlapping opens (a Library click while the agent opens one) never orphan an editor.

import type { PenDoc } from './bridge.ts'

/** A save failed and the canvas stayed live; the user was already told (`onSaveFailed`). */
export class SaveFailedError extends Error {
  override name = 'SaveFailedError'
}

export interface SavingBridge {
  save: (timeoutMs?: number) => Promise<boolean>
  dispose: () => void
}

export interface Live<B> {
  bridge: B
  doc: PenDoc
  epoch: number
  sessionId: null | string
}

export class LiveCanvas<B extends SavingBridge> {
  private live: Live<B> | null = null
  private epoch = 0
  // Plugin teardown happened: this canvas is finished, and no switch may complete after it.
  private torndown = false
  private queue: Promise<unknown> = Promise.resolve()
  private readonly makeBridge: (live: Live<B>) => B
  private readonly onSaveFailed: (message: string) => void

  constructor(makeBridge: (live: Live<B>) => B, onSaveFailed: (message: string) => void = () => undefined) {
    this.makeBridge = makeBridge
    this.onSaveFailed = onSaveFailed
  }

  get current(): Live<B> | null {
    return this.live
  }

  /**
   * Make a canvas live for `sessionId`: `doc`, or the one `make()` returns (a new canvas). The live
   * canvas is saved first, before `make()` runs, so a refused switch creates nothing, and again right
   * before its editor goes, so an edit made while `make()` ran is kept too.
   */
  open(sessionId: null | string, doc: PenDoc | (() => Promise<PenDoc>)): Promise<Live<B>> {
    return this.serial(async () => {
      this.ensureOpen()
      const reuse = (target: PenDoc) => {
        const live = this.live

        if (live && live.doc.path === target.path) {
          live.sessionId = sessionId ?? live.sessionId

          return live
        }

        return null
      }

      const same = typeof doc === 'function' ? null : reuse(doc)

      if (same) {
        return same
      }

      await this.flush()
      this.ensureOpen()
      let target = doc as PenDoc

      if (typeof doc === 'function') {
        target = await doc()
        this.ensureOpen()
        await this.flush()
        this.ensureOpen()
      }

      const kept = reuse(target)

      if (kept) {
        return kept
      }

      this.live?.bridge.dispose()
      const next: Live<B> = { bridge: null as unknown as B, doc: target, epoch: ++this.epoch, sessionId }

      next.bridge = this.makeBridge(next)
      this.live = next

      return next
    })
  }

  /** Save the live canvas, then let it go. A failed save throws and keeps it live. */
  close(saveTimeoutMs?: number): Promise<void> {
    return this.serial(async () => {
      const live = this.live

      if (!live) {
        return
      }

      await this.flush(saveTimeoutMs)

      if (this.live === live) {
        this.drop()
      }
    })
  }

  /**
   * Plugin teardown: one bounded save attempt, then the canvas goes regardless. It does not wait behind
   * a switch in progress; that switch, and any queued or later one, is refused instead.
   */
  async teardown(saveTimeoutMs: number): Promise<void> {
    this.torndown = true
    const live = this.live

    if (live) {
      await live.bridge.save(saveTimeoutMs)
    }

    this.drop()
  }

  /** Let the live canvas go now, unsaved (its tab is already gone). */
  drop(): void {
    const live = this.live

    this.live = null
    live?.bridge.dispose()
  }

  /** Refuse to go on once teardown happened. */
  private ensureOpen(): void {
    if (this.torndown) {
      throw new Error('The canvas closed.')
    }
  }

  private async flush(timeoutMs?: number): Promise<void> {
    const live = this.live

    if (live && !(await live.bridge.save(timeoutMs))) {
      const message = `Could not save "${live.doc.name}". It is still open with your edits; try again.`

      this.onSaveFailed(message)
      throw new SaveFailedError(message)
    }
  }

  private serial<T>(run: () => Promise<T>): Promise<T> {
    const result = this.queue.then(run, run)

    this.queue = result.catch(() => undefined)

    return result
  }
}
