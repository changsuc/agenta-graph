import { execFile } from "node:child_process";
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
