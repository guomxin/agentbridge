import test from "node:test";
import assert from "node:assert/strict";
import { isCurrentOwnOaPendingQuery } from "../agentbridge/workspace/static/workspace_quick_query.mjs";

test("only explicit current personal OA pending reads use the closed shortcut", () => {
  for (const text of ["查看OA待办", "查询 OA 待办。", "查一下OA待办", "帮我查询OA待办",
    "查看我当前的OA待办事项", "查询本人当前ＯＡ待办？", "查看我的OA待办！",
    "请帮我看一下我的 OA 待办事项列表。", "我目前有哪些ＯＡ待办事项？", "我的OA待办有哪些",
    "我的 OA 里有哪些待办？", "列出当前 OA 待办", "帮我查下 OA 待办列表", "请看看我的OA待办"]) {
    assert.equal(isCurrentOwnOaPendingQuery(text), true, text);
  }
  for (const text of ["查询昨天OA待办", "查询张三的OA待办", "查看OA待办并审批", "查询OA待办后处理周报",
    "不要查看OA待办", "翻译：查看OA待办", "“查看OA待办”", "查看OA待办\n并提交", "查\n看OA待办",
    "查看OA待办，再查询会议室", "查看OA已办", "查看OA待办（仅会议）", "查看OA待办??",
    "OA待办", "办理我的OA待办", "我的OA待办有哪些需要审批？", "我今天有哪些OA待办",
    "请帮我看看明天的OA待办", "列出当前OA待办并按金额排序", "目前有哪些OA待办？\n全部同意",
    "请看看他的OA待办", "帮我看一下OA待办和已办", "列出OA待办列表列表", "查看OA待办事项事项",
    "我的OA待办有多少", "我有哪些待办", "查一下OA待办详情", "请帮我查看OA待办\u200b", "", null]) {
    assert.equal(isCurrentOwnOaPendingQuery(text), false, text);
  }
});
