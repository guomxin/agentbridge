import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { staticToolScope, boundToolScope } from "../lib/tool-scopes.js";
import { AGENTBRIDGE_GOVERNED_ENTRY_TOOL_NAMES, isIndependentTaskEntryTool } from "../lib/proxy-tools.js";
import { businessViewForInteraction, interactionEntryLabel } from "../lib/interaction-business-view.js";

test("product initiation exposes approval preparation only within the OA pending grant", () => {
  const prepare = "oa_product_initiation_approval_prepare";
  const manifest = JSON.parse(readFileSync(new URL("../openclaw.plugin.json", import.meta.url)));
  assert.equal(isIndependentTaskEntryTool(prepare), true);
  for (const scope of [new Set(manifest.contracts.tools), new Set(AGENTBRIDGE_GOVERNED_ENTRY_TOOL_NAMES),
    staticToolScope("oa_pending"), boundToolScope({skillId: "oa-pending", profile: "single"}),
    boundToolScope({skillId: "oa-pending", profile: "batch"})]) {
    assert.equal(scope.has(prepare), true);
    assert.equal(scope.has("oa_product_initiation_approve"), false);
  }
  const otherGrant = boundToolScope({skillId: "oa-pending", profile: "single",
    execution: {capabilities: ["oa.leave.approval.prepare"]}});
  assert.equal(otherGrant.has(prepare), false);
});

test("product initiation shows a review entry and ignores untrusted approval labels", () => {
  const businessView = {schemaVersion: "agentbridge.business-view.v1", profileVersion: "1",
    viewKind: "approval", profileId: "oa.product_initiation.approval", entryLabel: "同意立项"};
  assert.deepEqual(businessViewForInteraction({type: "business_input", display: {businessView}}), {
    profileId: "oa.product_initiation.approval", viewKind: "approval", entryLabel: "核对产品立项"});
  assert.equal(businessViewForInteraction({type: "business_input", display: {
    businessView: {...businessView, viewKind: "form"}}}), null);
  assert.equal(interactionEntryLabel({type: "execution_authorization", display: {actionView: {
    schemaVersion: "agentbridge.action-view.v1", capabilityId: "oa.product_initiation.approve",
    entryLabel: "同意立项"}}}), "核对产品立项");
});

for (const [kind, label] of [["research_project", "核对研发项目立项"], ["config_library", "核对配置库申请"]]) {
  test(`${kind} requires its own permission and exposes only the review step`, () => {
    const prepare = `oa_${kind}_approval_prepare`, commit = `oa_${kind}_approve`;
    const manifest = JSON.parse(readFileSync(new URL("../openclaw.plugin.json", import.meta.url)));
    assert.equal(isIndependentTaskEntryTool(prepare), true);
    for (const scope of [new Set(manifest.contracts.tools), new Set(AGENTBRIDGE_GOVERNED_ENTRY_TOOL_NAMES),
      staticToolScope("oa_pending"), boundToolScope({skillId: "oa-pending", profile: "single"}),
      boundToolScope({skillId: "oa-pending", profile: "batch"})]) {
      assert.equal(scope.has(prepare), true);
      assert.equal(scope.has(commit), false);
    }
    for (const granted of ["product_initiation", "standard_collaboration", "research_project", "config_library"]) {
      const scope = boundToolScope({skillId: "oa-pending", profile: "single",
        execution: {capabilities: [`oa.${granted}.approval.prepare`]}});
      assert.equal(scope.has(prepare), granted === kind);
      assert.equal(scope.has(commit), false);
    }
    const profileId = `oa.${kind}.approval`;
    const businessView = {schemaVersion: "agentbridge.business-view.v1", profileVersion: "1",
      viewKind: "approval", profileId, entryLabel: "已通过"};
    assert.deepEqual(businessViewForInteraction({type: "business_input", display: {businessView}}),
      {profileId, viewKind: "approval", entryLabel: label});
    assert.equal(businessViewForInteraction({type: "business_input", display: {
      businessView: {...businessView, viewKind: "form"}}}), null);
  });
}
