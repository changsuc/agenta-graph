import { randomUUID } from "node:crypto";
import { FSWatcher, watch } from "node:fs";
import { chmod, mkdir, readFile, readdir, rename, stat, unlink, writeFile } from "node:fs/promises";
import { homedir } from "node:os";
import { join } from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import type * as vscode from "vscode";

interface Terminal {
  readonly name: string;
  readonly processId: PromiseLike<number | undefined>;
  sendText(text: string, addNewLine?: boolean): void;
}

interface InjectorOptions {
  inboxDir: string;
  getTerminals: () => readonly Terminal[];
  delayFn?: (ms: number) => PromiseLike<void>;
  pidTimeoutMs?: number;
}

interface InjectionRequest {
  id: string;
  ancestor_pids: number[];
  text?: unknown;
  created_at: number;
}

function missing(error: unknown): boolean {
  return (error as NodeJS.ErrnoException).code === "ENOENT";
}

async function remove(path: string): Promise<void> {
  try {
    await unlink(path);
  } catch (error) {
    if (!missing(error)) throw error;
  }
}

async function writeAck(path: string, ack: object): Promise<void> {
  const temporary = `${path}.${randomUUID()}.tmp`;
  try {
    await writeFile(temporary, JSON.stringify(ack), { mode: 0o600, flag: "wx" });
    await rename(temporary, path);
  } finally {
    await remove(temporary);
  }
}

async function resolveTerminalPid(terminal: Terminal, timeoutMs: number): Promise<number | undefined> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    return await Promise.race<number | undefined>([
      Promise.resolve(terminal.processId),
      new Promise<undefined>(resolve => {
        timer = setTimeout(() => resolve(undefined), timeoutMs);
      }),
    ]);
  } catch {
    return undefined;
  } finally {
    if (timer) clearTimeout(timer);
  }
}

/** Watches the shared inbox and claims requests only for this window's terminals. */
export class FeishuTerminalInjector {
  private readonly delayFn: (ms: number) => PromiseLike<void>;
  private readonly pidTimeoutMs: number;
  private watcher?: FSWatcher;
  private timer?: ReturnType<typeof setInterval>;
  private running?: Promise<void>;
  private disposed = false;

  constructor(private readonly options: InjectorOptions) {
    this.delayFn = options.delayFn ?? delay;
    this.pidTimeoutMs = options.pidTimeoutMs ?? 250;
  }

  start(): this {
    if (this.disposed || this.timer) return this;
    this.timer = setInterval(() => void this.sweep(), 1000);
    void this.sweep();
    return this;
  }

  /** Coalesce watcher notifications and interval sweeps within a window. */
  sweep(): Promise<void> {
    if (this.disposed) return Promise.resolve();
    if (!this.running) {
      this.running = this.scan().catch(() => {
        // Retry transient filesystem failures on the next sweep.
      }).finally(() => { this.running = undefined; });
    }
    return this.running;
  }

  private async scan(): Promise<void> {
    const { inboxDir } = this.options;
    await mkdir(inboxDir, { mode: 0o700, recursive: true });
    await chmod(inboxDir, 0o700);
    if (this.disposed) return;
    if (this.timer && !this.watcher) {
      try {
        this.watcher = watch(inboxDir, () => void this.sweep());
        this.watcher.on("error", () => {
          this.watcher?.close();
          this.watcher = undefined;
        });
      } catch {
        // The periodic sweep works even when filesystem watching is unavailable.
      }
    }
    for (const entry of await readdir(inboxDir, { withFileTypes: true })) {
      if (this.disposed) return;
      if (!entry.isFile()) continue;
      const path = join(inboxDir, entry.name);
      try {
        const info = await stat(path);
        if (Date.now() - info.mtimeMs > 60_000) {
          await remove(path);
        } else if (entry.name.endsWith(".json") && !entry.name.endsWith(".ack.json")) {
          await this.inject(path, entry.name.slice(0, -5));
        }
      } catch {
        // Another window may have claimed or removed the file. Continue the sweep.
      }
    }
  }

  private async inject(path: string, id: string): Promise<void> {
    const req = JSON.parse(await readFile(path, "utf8")) as InjectionRequest;
    if (!req || req.id !== id || !Number.isFinite(req.created_at) || !Array.isArray(req.ancestor_pids)) return;
    if (Date.now() - req.created_at * 1000 > 15_000) {
      await remove(path);
      return;
    }
    const terminals = this.options.getTerminals();
    const resolved = await Promise.all(terminals.map(async terminal => ({
      terminal,
      termPid: await resolveTerminalPid(terminal, this.pidTimeoutMs),
    })));
    for (const { terminal, termPid } of resolved) {
      if (termPid === undefined || !Number.isInteger(termPid) || !req.ancestor_pids.includes(termPid)) continue;
      if (this.disposed) return;
      if (Date.now() - req.created_at * 1000 > 15_000) {
        await remove(path);
        return;
      }
      const claimed = join(this.options.inboxDir, `${id}.claimed`);
      try {
        await rename(path, claimed);
      } catch (error) {
        if (missing(error)) return;
        throw error;
      }

      let ack: object;
      try {
        const payload = String(req.text ?? "").replace(/[\r\n]+/g, " ").trim();
        if (!payload) {
          ack = { ok: false, terminalName: terminal.name, pid: termPid, error: "Empty terminal input." };
        } else {
          terminal.sendText(payload, false);
          await this.delayFn(120);
          terminal.sendText("", true);
          ack = { ok: true, terminalName: terminal.name, pid: termPid };
        }
      } catch (error) {
        ack = { ok: false, terminalName: terminal.name, pid: termPid,
          error: error instanceof Error ? error.message : String(error) };
      }
      try {
        await writeAck(join(this.options.inboxDir, `${id}.ack.json`), ack);
      } finally {
        await remove(claimed);
      }
      return;
    }
  }

  dispose(): void {
    this.disposed = true;
    this.watcher?.close();
    this.watcher = undefined;
    clearInterval(this.timer);
    this.timer = undefined;
  }
}

export function startTerminalInjector(): vscode.Disposable {
  const api = require("vscode") as typeof vscode;
  return new FeishuTerminalInjector({
    inboxDir: join(homedir(), ".gemini", "antigravity-cli", "feishu_inbox"),
    getTerminals: () => api.window.terminals,
  }).start();
}
