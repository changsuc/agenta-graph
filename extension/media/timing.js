const durationUnits = [[86400, "d"], [3600, "h"], [60, "m"], [1, "s"]];

export function elapsedDuration(activeMs, runningSince, now) {
  return activeMs + (runningSince === undefined ? 0 : Math.max(0, now - runningSince));
}

export function formatDuration(milliseconds, format) {
  let seconds = Math.floor(milliseconds / 1000);
  if (!Number.isFinite(seconds) || seconds <= 0) return "0s";
  const largest = durationUnits.findIndex(([size]) => seconds >= size);
  const end = format === "compact" ? largest + (seconds >= 3600 ? 2 : 1) : durationUnits.length;
  const parts = [];
  for (const [size, unit] of durationUnits.slice(largest, end)) {
    const value = Math.floor(seconds / size);
    if (value) parts.push(value + unit);
    seconds %= size;
  }
  return parts.join(" ");
}

export function durationLabel(element, { activeMs, runningSince }, format = "compact", now = Date.now()) {
  const span = element("span", "duration", formatDuration(elapsedDuration(activeMs, runningSince, now), format));
  if (runningSince !== undefined) {
    span.dataset.runningSince = String(runningSince);
    span.dataset.baseMs = String(activeMs);
    span.dataset.durationFormat = format;
  }
  return span;
}

export function auditPhases(session, now = Date.now()) {
  const total = elapsedDuration(session.activeMs, session.runningSince, now);
  const durations = session.phases.map(phase => elapsedDuration(phase.activeMs, phase.runningSince, now));
  const slowest = durations.length < 2 ? -1 : durations.reduce((longest, duration, index) =>
    duration > (durations[longest] ?? 0) ? index : longest, -1);
  return durations.map((duration, index) => ({ percent: total ? (duration / total) * 100 : 0, slowest: index === slowest }));
}
