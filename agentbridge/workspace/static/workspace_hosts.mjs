const names = new Map([["openclaw", "OpenClaw"], ["nanobot", "NanoBot"], ["pi", "Pi"]]);

// Reply attribution belongs to the recorded dispatch or conversation turn.
// The current default may have changed since then.
export function hostName(source) {
  return names.get(source?.hostType) || source?.host?.display_name || "";
}

export function replyHostLabel(document, source) {
  const label = document.createElement("div");
  label.className = "reply-host";
  updateReplyHost(label, source);
  return label;
}

export function updateReplyHost(label, source) {
  const name = hostName(source);
  if (!name && label.textContent) return;
  const instance = source?.instanceId || source?.host?.instance_id;
  const text = name || "宿主未记录";
  if (label.textContent !== text) label.textContent = text;
  label.title = instance ? [name, instance].filter(Boolean).join(" · ") : text;
  label.hidden = false;
}
