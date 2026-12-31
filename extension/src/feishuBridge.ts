import { execFile, spawn } from "node:child_process";
import { closeSync, existsSync, mkdirSync, openSync, readFileSync, rmSync, statSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join } from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { promisify } from "node:util";
import { notifySettingsView, readNotifyConfig, redactNotifyText } from "./notify";

export interface BridgeStatus {
  state: "connected" | "starting" | "stopped" | "error" | "missing_deps" | "not_configured";
  pid?: number;
  updatedAt?: number;
  lastError?: string;
  messagesHandled?: number;
  depsInstalled: boolean;
  scriptInstalled: boolean;
}

const run = promisify(execFile);

function readRecord(file: string): Record<string, unknown> {
  try {
    const value = JSON.parse(readFileSync(file, "utf8"));
    return value && typeof value === "object" && !Array.isArray(value) ? value : {};
  } catch {
    return {};
  }
}

function livePid(value: unknown): number | undefined {
  if (typeof value !== "number" || !Number.isSafeInteger(value) || value <= 0) return undefined;
  try {
    process.kill(value, 0);
    return value;
  } catch (error) {
    return (error as NodeJS.ErrnoException).code === "EPERM" ? value : undefined;
  }
}

function nonnegativeNumber(value: unknown): number | undefined {
  return typeof value === "number" && Number.isFinite(value) && value >= 0 ? value : undefined;
}

export class FeishuBridgeManager {
  private readonly configPath: string;
  private readonly venvPath: string;
  private readonly pythonPath: string;
  private readonly scriptPath: string;
  private readonly statusPath: string;
  private readonly logPath: string;
  private readonly launchPath: string;
  private readonly lockPath: string;
  private trackedPid?: number;
  private launchError?: string;
  private installError?: string;

  constructor(home = homedir()) {
    const configDir = join(home, ".gemini", "config");
    const runtimeDir = join(home, ".gemini", "antigravity-cli");
    this.configPath = join(configDir, "notify.json");
    this.venvPath = join(configDir, "feishu-venv");
    this.pythonPath = join(this.venvPath, "bin", "python");
    this.scriptPath = join(configDir, "hooks", "feishu_bridge.py");
    this.statusPath = join(runtimeDir, "feishu_bridge_status.json");
    this.logPath = join(runtimeDir, "feishu_bridge.log");
    // The hook owns its status file; the launch record covers the interval before Python publishes it.
    this.launchPath = join(runtimeDir, "feishu_bridge_launch.json");
    this.lockPath = join(runtimeDir, ".feishu_bridge.lock");
  }

  private configuration() {
    return notifySettingsView(readNotifyConfig(this.configPath));
  }

  private redact(text: string): string {
    return redactNotifyText(text, readNotifyConfig(this.configPath));
  }

  getBridgeStatus(): BridgeStatus {
    const raw = readRecord(this.statusPath);
    const launch = readRecord(this.launchPath);
    const statusPid = livePid(raw.pid);
    const launchPid = livePid(this.trackedPid) ?? livePid(launch.pid);
    const pid = statusPid ?? launchPid;
    const depsInstalled = existsSync(this.pythonPath) && !this.installError;
    const scriptInstalled = existsSync(this.scriptPath);
    const settings = this.configuration();
    const configured = settings.feishuEnabled && settings.feishuMode === "app"
      && settings.feishuAppId && settings.feishuHasAppSecret;
    const statusMatches = statusPid !== undefined && statusPid === pid;
    let state: BridgeStatus["state"];
    if (pid) {
      state = statusMatches && (raw.state === "connected" || raw.state === "error" || raw.state === "starting" || raw.state === "stopped")
        ? raw.state : "starting";
    } else if (!configured) {
      state = "not_configured";
    } else if (!depsInstalled || !scriptInstalled) {
      state = "missing_deps";
    } else {
      state = this.launchError || raw.state === "error" ? "error" : "stopped";
    }
    const relevant = statusMatches || !pid;
    return {
      state, pid, depsInstalled, scriptInstalled,
      updatedAt: nonnegativeNumber(relevant ? raw.updated_at : launch.updated_at),
      lastError: this.installError ?? this.launchError
        ?? (relevant && typeof raw.last_error === "string" ? this.redact(raw.last_error) : undefined),
      messagesHandled: relevant ? nonnegativeNumber(raw.messages_handled) : undefined,
    };
  }

  private async withLock<T>(action: () => Promise<T>): Promise<T> {
    mkdirSync(dirname(this.lockPath), { recursive: true });
    const acquire = () => writeFileSync(this.lockPath, JSON.stringify({ pid: process.pid }), { flag: "wx", mode: 0o600 });
    try {
      acquire();
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== "EEXIST") throw error;
      const owner = readRecord(this.lockPath);
      // An empty file may belong to a concurrent writer that just opened it.
      if (livePid(owner.pid) || (!owner.pid && Date.now() - statSync(this.lockPath).mtimeMs < 60_000)) {
        throw new Error("Another Feishu bridge action is in progress.");
      }
      rmSync(this.lockPath, { force: true });
      acquire();
    }
    try {
      return await action();
    } finally {
      rmSync(this.lockPath, { force: true });
    }
  }

  private async launch(): Promise<BridgeStatus> {
    const status = this.getBridgeStatus();
    if (status.pid || status.state === "not_configured" || status.state === "missing_deps") return status;
    mkdirSync(dirname(this.logPath), { recursive: true });
    const log = openSync(this.logPath, "a", 0o600);
    this.launchError = undefined;
    try {
      const child = spawn(this.pythonPath, [this.scriptPath], {
        detached: true, stdio: ["ignore", log, log],
      });
      await new Promise<void>((resolve, reject) => {
        child.once("spawn", resolve);
        child.once("error", reject);
      });
      this.trackedPid = child.pid;
      child.unref();
      if (child.pid) {
        try {
          writeFileSync(this.launchPath, JSON.stringify({ pid: child.pid, updated_at: Date.now() / 1000 }), { mode: 0o600 });
        } catch (error) {
          child.kill("SIGTERM");
          throw error;
        }
      }
      return this.getBridgeStatus();
    } catch (error) {
      this.launchError = this.redact(error instanceof Error ? error.message : String(error));
      throw error;
    } finally {
      closeSync(log);
    }
  }

  startBridge(): Promise<BridgeStatus> {
    const current = this.getBridgeStatus();
    if (current.pid) return Promise.resolve(current);
    return this.withLock(() => this.launch());
  }

  private async isBridgeProcess(pid: number): Promise<boolean> {
    if (pid === this.trackedPid) return true;
    try {
      const { stdout } = await run("ps", ["-p", String(pid), "-o", "command="], { timeout: 2_000 });
      return stdout.includes("feishu_bridge.py");
    } catch {
      return false;
    }
  }

  private resolveUvBinary(): string {
    for (const candidate of [
      join(homedir(), ".local", "bin", "uv"),
      join(homedir(), ".cargo", "bin", "uv"),
      "/opt/homebrew/bin/uv",
      "/usr/local/bin/uv",
    ]) {
      if (existsSync(candidate)) return candidate;
    }
    return "uv";
  }

  private async terminate(): Promise<BridgeStatus> {
    const { pid } = this.getBridgeStatus();
    if (pid) {
      if (pid === process.pid) throw new Error("Invalid Feishu bridge PID.");
      if (await this.isBridgeProcess(pid)) {
        try {
          process.kill(pid, "SIGTERM");
        } catch (error) {
          if ((error as NodeJS.ErrnoException).code !== "ESRCH") throw error;
        }
        const deadline = Date.now() + 5_000;
        while (livePid(pid) && Date.now() < deadline) await delay(100);
        if (livePid(pid)) throw new Error("Feishu bridge has not stopped after SIGTERM.");
      }
    }
    this.trackedPid = undefined;
    this.launchError = undefined;
    rmSync(this.statusPath, { force: true });
    rmSync(this.launchPath, { force: true });
    return this.getBridgeStatus();
  }

  stopBridge(): Promise<BridgeStatus> {
    return this.withLock(() => this.terminate());
  }

  restartBridge(): Promise<BridgeStatus> {
    return this.withLock(async () => {
      await this.terminate();
      return this.launch();
    });
  }

  async installBridgeDeps(): Promise<{ ok: boolean; output: string }> {
    const lines: string[] = [];
    const command = async (binary: string, args: string[]) => {
      try {
        const { stdout, stderr } = await run(binary, args, { timeout: 240_000, maxBuffer: 1024 * 1024 });
        lines.push(stdout, stderr);
        return true;
      } catch (error) {
        const failure = error as { stdout?: string; stderr?: string; message?: string };
        lines.push(failure.stdout ?? "", failure.stderr ?? "", failure.message ?? "");
        return false;
      }
    };
    try {
      return await this.withLock(async () => {
        mkdirSync(dirname(this.venvPath), { recursive: true });
        const uvBin = this.resolveUvBinary();
        const uvReady = existsSync(this.pythonPath) || await command(uvBin, ["venv", this.venvPath]);
        let ok = uvReady && await command(uvBin, ["pip", "install", "--python", this.pythonPath, "lark-oapi"]);
        if (!ok) {
          const pythonReady = await command("python3", ["-m", "venv", this.venvPath]);
          ok = pythonReady && await command(this.pythonPath, ["-m", "pip", "install", "lark-oapi"]);
        }
        const output = this.redact(lines.filter(Boolean).join("\n"));
        this.installError = ok ? undefined : output.slice(-1200) || "SDK installation failed.";
        return { ok, output };
      });
    } catch (error) {
      return { ok: false, output: this.redact(error instanceof Error ? error.message : String(error)) };
    }
  }

  async autoStartBridge(): Promise<BridgeStatus> {
    const settings = this.configuration();
    const status = this.getBridgeStatus();
    if (settings.feishuAutoStartBridge && settings.feishuEnabled && settings.feishuMode === "app"
      && settings.feishuAppId && settings.feishuHasAppSecret && status.depsInstalled && status.scriptInstalled && !status.pid) {
      return this.startBridge();
    }
    return status;
  }
}

const bridge = new FeishuBridgeManager();
export const getBridgeStatus = () => bridge.getBridgeStatus();
export const startBridge = () => bridge.startBridge();
export const stopBridge = () => bridge.stopBridge();
export const restartBridge = () => bridge.restartBridge();
export const installBridgeDeps = () => bridge.installBridgeDeps();
export const autoStartBridge = () => bridge.autoStartBridge();
