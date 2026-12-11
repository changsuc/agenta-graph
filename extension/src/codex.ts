import { execFile, spawn } from "node:child_process";
import { constants } from "node:fs";
import { access, stat } from "node:fs/promises";
import { delimiter, resolve } from "node:path";
import { promisify } from "node:util";

const bundledCodex = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex";
const run = promisify(execFile);

export async function resolveCodexBinary(env: NodeJS.ProcessEnv = process.env, bundledPath = bundledCodex): Promise<string | undefined> {
  const onPath = (name: string) => (env.PATH ?? "").split(delimiter).filter(Boolean).map(directory => resolve(directory, name));
  const override = env.CODEX_BIN?.trim();
  const overrides = override ? (/[/\\]/.test(override) ? [resolve(override)] : onPath(override)) : [];
  const candidates = [...overrides, ...onPath(process.platform === "win32" ? "codex.exe" : "codex"), bundledPath];
  for (const file of new Set(candidates)) {
    try {
      if (!(await stat(file)).isFile()) continue;
      await access(file, constants.X_OK);
      return file;
    } catch {
      // Continue to the next candidate when this path is missing or not executable.
    }
  }
  return undefined;
}

export function resumeCommand(threadId: string): string {
  const argument = /^[\w-]+$/.test(threadId) ? threadId : "'" + threadId.replaceAll("'", "'\\''") + "'";
  return "codex resume " + (threadId.startsWith("-") ? "-- " : "") + argument;
}

export function threadDeepLink(threadId: string): string {
  return "codex://threads/" + encodeURIComponent(threadId);
}

export async function queuePrompt(root: string, threadId: string, prompt: string): Promise<{ warning?: string }> {
  const executable = await resolveCodexBinary();
  if (!executable) throw new Error("Codex CLI was not found. Set CODEX_BIN to its executable or add codex to PATH.");
  const flag = (name: string, value: string) => value.startsWith("-") ? [name + "=" + value] : [name, value];
  try {
    const { stderr } = await run(executable, ["queue", "--resume", ...flag("--thread", threadId), ...flag("--message", prompt)], { cwd: root });
    const warning = stderr?.trim().replaceAll(prompt, "[prompt]").slice(0, 500) || undefined;
    return warning ? { warning } : {};
  } catch (error) {
    const { stderr, code } = error as { stderr?: string; code?: number | string };
    const detail = stderr?.trim().replaceAll(prompt, "[prompt]").slice(0, 500);
    throw new Error(detail || "Codex CLI exited with " + (code ?? "an unknown error") + ".");
  }
}

export async function sendExecPrompt(root: string, threadId: string, prompt: string): Promise<void> {
  const executable = await resolveCodexBinary();
  if (!executable) throw new Error("Codex CLI was not found. Set CODEX_BIN to its executable or add codex to PATH.");
  await new Promise<void>((resolvePromise, rejectPromise) => {
    const child = spawn(
      executable,
      ["exec", "resume", "--skip-git-repo-check", threadId, "-"],
      { cwd: root, stdio: ["pipe", "pipe", "pipe"] },
    );
    let stderr = "";
    child.stderr.on("data", chunk => {
      if (stderr.length < 4096) stderr += String(chunk);
    });
    child.on("error", rejectPromise);
    child.on("close", code => {
      if (code === 0) {
        resolvePromise();
      } else {
        const detail = stderr.trim().replaceAll(prompt, "[prompt]").slice(0, 500);
        rejectPromise(new Error(detail || "Codex exec resume exited with " + (code ?? "an unknown error") + "."));
      }
    });
    child.stdin.end(prompt);
  });
}

const defaultAgyPaths = ["/opt/homebrew/bin/agy", "/usr/local/bin/agy"];

export async function resolveAgyBinary(env: NodeJS.ProcessEnv = process.env): Promise<string | undefined> {
  const onPath = (name: string) => (env.PATH ?? "").split(delimiter).filter(Boolean).map(directory => resolve(directory, name));
  const override = env.AGY_BIN?.trim();
  const overrides = override ? (/[/\\]/.test(override) ? [resolve(override)] : onPath(override)) : [];
  const candidates = [...overrides, ...onPath(process.platform === "win32" ? "agy.exe" : "agy"), ...defaultAgyPaths];
  for (const file of new Set(candidates)) {
    try {
      if (!(await stat(file)).isFile()) continue;
      await access(file, constants.X_OK);
      return file;
    } catch {
      // Continue checking remaining candidates.
    }
  }
  return undefined;
}

export function agyResumeCommand(conversationId: string): string {
  const argument = /^[\w-]+$/.test(conversationId) ? conversationId : "'" + conversationId.replaceAll("'", "'\\''") + "'";
  return "agy --resume " + argument;
}

export async function sendAgyPrompt(root: string, conversationId: string, prompt: string): Promise<{ response?: string }> {
  const executable = await resolveAgyBinary();
  if (!executable) throw new Error("Antigravity CLI (agy) was not found. Set AGY_BIN or add agy to PATH.");
  try {
    const { stdout } = await run(
      executable,
      ["--resume", conversationId, "-p", prompt, "--output-format", "json"],
      { cwd: root, timeout: 300_000, maxBuffer: 16 * 1024 * 1024 },
    );
    try {
      const parsed = JSON.parse(stdout) as { response?: string };
      return { response: typeof parsed.response === "string" ? parsed.response.trim() : undefined };
    } catch {
      return { response: stdout.trim() || undefined };
    }
  } catch (error) {
    const { stderr, code } = error as { stderr?: string; code?: number | string };
    const detail = stderr?.trim().replaceAll(prompt, "[prompt]").slice(0, 500);
    throw new Error(detail || "Agy CLI exited with " + (code ?? "an unknown error") + ".");
  }
}
