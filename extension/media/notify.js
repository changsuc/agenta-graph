export function setNotifyButton(button, enabled) {
  button.setAttribute("aria-pressed", String(enabled));
  button.setAttribute("aria-label", enabled ? "Notifications: On" : "Notifications: Muted");
  button.title = enabled ? "Notifications: On (click to mute)" : "Notifications: Muted (click to enable)";
}

export function createUnreadDot(element) {
  const dot = element("span", "unread-dot");
  dot.title = "Unread session update";
  return dot;
}
