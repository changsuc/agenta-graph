export interface ProviderBadgeSettings {
  openai: boolean;
  gemini: boolean;
  claude: boolean;
}

export interface WorkflowDisplaySettings {
  showCommanders: boolean;
  showAuditBadge: boolean;
  showPhaseRange: boolean;
  showTiming: boolean;
}

export interface UiSettings {
  badges: ProviderBadgeSettings;
  workflow: WorkflowDisplaySettings;
}

export interface UiSettingsPatch {
  badges?: Partial<ProviderBadgeSettings>;
  workflow?: Partial<WorkflowDisplaySettings>;
}

export function defaultUiSettings(): UiSettings {
  return {
    badges: {
      openai: false,
      gemini: true,
      claude: true,
    },
    workflow: {
      showCommanders: true,
      showAuditBadge: true,
      showPhaseRange: true,
      showTiming: true,
    },
  };
}

function record(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : {};
}

function bool(value: unknown, fallback: boolean): boolean {
  return typeof value === "boolean" ? value : fallback;
}

export function normalizeUiSettings(raw: unknown): UiSettings {
  const defaults = defaultUiSettings();
  const root = record(raw);
  const badges = record(root.badges);
  const workflow = record(root.workflow);
  return {
    badges: {
      openai: bool(badges.openai, defaults.badges.openai),
      gemini: bool(badges.gemini, defaults.badges.gemini),
      claude: bool(badges.claude, defaults.badges.claude),
    },
    workflow: {
      showCommanders: bool(workflow.showCommanders, defaults.workflow.showCommanders),
      showAuditBadge: bool(workflow.showAuditBadge, defaults.workflow.showAuditBadge),
      showPhaseRange: bool(workflow.showPhaseRange, defaults.workflow.showPhaseRange),
      showTiming: bool(workflow.showTiming, defaults.workflow.showTiming),
    },
  };
}

export function mergeUiSettings(current: UiSettings, patch: UiSettingsPatch): UiSettings {
  const base = normalizeUiSettings(current);
  const badges = record(patch?.badges);
  const workflow = record(patch?.workflow);
  return {
    badges: {
      openai: bool(badges.openai, base.badges.openai),
      gemini: bool(badges.gemini, base.badges.gemini),
      claude: bool(badges.claude, base.badges.claude),
    },
    workflow: {
      showCommanders: bool(workflow.showCommanders, base.workflow.showCommanders),
      showAuditBadge: bool(workflow.showAuditBadge, base.workflow.showAuditBadge),
      showPhaseRange: bool(workflow.showPhaseRange, base.workflow.showPhaseRange),
      showTiming: bool(workflow.showTiming, base.workflow.showTiming),
    },
  };
}
