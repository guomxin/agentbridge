// Match the closed list-only grammar in core/quick_queries.py. Never infer
// ownership, access, filters or an action from a substring of a longer turn.
const CURRENT_OWN_OA_PENDING = new Set();
for (const prefix of ["", "请", "帮我", "请帮我"]) {
  for (const verb of ["查", "查下", "查一下", "查查", "查询", "查询一下", "查看", "看看", "看下", "看一下", "列出", "列一下"]) {
    for (const scope of ["", "我的", "当前", "目前", "我当前的", "我现在的", "本人", "本人当前"]) {
      CURRENT_OWN_OA_PENDING.add(`${prefix}${verb}${scope}oa待办`);
    }
  }
}
const PENDING_QUESTIONS = new Set([
  "我有哪些oa待办", "我现在有哪些oa待办", "我目前有哪些oa待办", "我当前有哪些oa待办",
  "目前有哪些oa待办", "当前有哪些oa待办", "现在有哪些oa待办",
  "oa有哪些待办", "oa里有哪些待办", "我的oa有哪些待办", "我的oa里有哪些待办",
]);
const PENDING_SUBJECTS = new Set(["oa待办", "我的oa待办", "当前oa待办", "我当前的oa待办", "我现在的oa待办"]);

export function isCurrentOwnOaPendingQuery(message) {
  if (typeof message !== "string" || message.length > 160 || [...message].length > 80) return false;
  const plain = message.normalize("NFKC").replace(/^[ \t\r\n]+|[ \t\r\n]+$/g, "").replace(/[ \t]/g, "")
    .replace(/[。.!?]$/, "").toLowerCase();
  if (plain.endsWith("有哪些")) return PENDING_SUBJECTS.has(plain.replace(/(?:事项)?有哪些$/, ""));
  return PENDING_QUESTIONS.has(plain.replace(/事项$/, "")) ||
    CURRENT_OWN_OA_PENDING.has(plain.replace(/列表$/, "").replace(/事项$/, ""));
}
