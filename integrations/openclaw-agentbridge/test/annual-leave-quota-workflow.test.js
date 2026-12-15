import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { staticToolScope, boundToolScope } from "../lib/tool-scopes.js";
import { AGENTBRIDGE_GOVERNED_ENTRY_TOOL_NAMES, isIndependentTaskEntryTool } from "../lib/proxy-tools.js";
import { businessViewForInteraction, interactionEntryLabel } from "../lib/interaction-business-view.js";

const prepare = "oa_annual_leave_quota_approval_prepare";

test("annual leave quota enters the governed OA pending scope without exposing a direct commit", () => {
  const manifest = JSON.parse(readFileSync(new URL("../openclaw.plugin.json", import.meta.url)));
  assert.equal(manifest.contracts.tools.includes(prepare), true);
  assert.equal(AGENTBRIDGE_GOVERNED_ENTRY_TOOL_NAMES.includes(prepare), true);
  assert.equal(isIndependentTaskEntryTool(prepare), true);
  for (const scope of [staticToolScope("oa_pending"), ...["single", "batch"].map(profile =>
    boundToolScope({skillId: "oa-pending", profile}))]) {
    assert.equal(scope.has(prepare), true);
    assert.equal(scope.has("oa_annual_leave_quota_approve"), false);
    assert.equal(scope.has("oa_annual_leave_quota_acknowledgement_prepare"), false);
  }
});

test("annual leave quota approval uses its own static review entry for fields and authorization", () => {
  const businessView = {schemaVersion: "agentbridge.business-view.v1", profileVersion: "1",
    viewKind: "approval", profileId: "oa.annual_leave_quota.approval", entryLabel: "修改处理方式"};
  assert.deepEqual(businessViewForInteraction({type: "business_input", display: {businessView}}), {
    profileId: "oa.annual_leave_quota.approval", viewKind: "approval", entryLabel: "核对年假剩余额度处理"});
  assert.equal(businessViewForInteraction({type: "business_input", display: {
    businessView: {...businessView, profileId: "oa.annual_leave_quota.acknowledgement"}}}), null);
  assert.equal(interactionEntryLabel({type: "execution_authorization", display: {actionView: {
    schemaVersion: "agentbridge.action-view.v1", capabilityId: "oa.annual_leave_quota.approve",
    entryLabel: "修改处理方式"}}}), "核对年假剩余额度处理");
});
