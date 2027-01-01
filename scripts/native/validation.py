"""Native macOS/Linux validation entry point."""
from __future__ import annotations
import sys
import os
import subprocess
import tempfile
import uuid
from pathlib import Path
from common import ROOT, run
from scripts import ci_validation, ci_validation_plan
from scripts.validation_plan import WORKSPACE_NODE


HOST_QUALIFICATION_TESTS = (
    'tests/test_native_host_qualification.py', 'tests/test_host_release_echo.py',
    'tests/test_openclaw_release_workspace.py', 'tests/test_nanobot_release_workspace.py',
)


SHARED_TOOL_TESTS = (
    'tests/test_material_internal_reads.py', 'tests/test_native_method_sources.py', 'tests/test_native_daily_selection.py',
    'tests/test_native_database_continuity.py', 'tests/test_native_trial_continuity.py',
    'tests/test_native_tool_protocol.py', 'tests/test_native_tool_baseline.py',
    'tests/test_native_six_endpoints.py', 'tests/test_native_cross_endpoint.py', 'tests/test_native_concurrency.py',
    'tests/test_native_tool_yuque.py', 'tests/test_native_read_routes.py',
    'tests/test_native_read_groups.py', 'tests/test_native_database_history.py',
    'tests/test_native_read_schemas.py', 'tests/test_native_links.py', 'tests/test_central_storage.py',
    'tests/test_native_delivery.py', 'tests/test_native_reports.py',
    'tests/test_native_files.py', 'tests/test_native_watches.py',
    'tests/test_native_choices.py', 'tests/test_native_progress.py',
    'tests/test_native_media_lookup.py', 'tests/test_native_cross_files.py',
    'tests/test_native_smartlight_expiry.py', 'tests/test_native_parity.py',
    'tests/test_native_private_inputs.py', 'tests/test_native_trusted_routes.py',
    'tests/test_native_trusted_schedule.py',
    'tests/test_native_authoring.py', 'tests/test_native_authoring_routes.py', 'tests/test_native_plans.py',
    'tests/test_native_skill_resources.py', 'tests/test_native_preferences.py',
    'tests/test_native_drafts.py', 'tests/test_native_evaluations.py',
    'tests/test_conversation_autonomy.py', 'tests/test_native_multisource.py',
    'tests/test_native_revalidation.py', 'tests/test_native_turn_limits.py', 'tests/test_native_effect_boundaries.py',
    'tests/test_native_evidence_trials.py',
    'tests/test_native_context_decisions.py', 'tests/test_native_media_autonomy.py',
    'tests/test_native_opinion_context.py', 'tests/test_native_host_queries.py',
    'tests/test_native_partial_requests.py', 'tests/test_native_form_proposals.py',
    'tests/test_native_workflow_lists.py', 'tests/test_conversation_confirmed_oa_read.py',
    'tests/test_native_alarm_receipts.py',
    'tests/test_oa_continuity.py',
    'tests/test_native_material_selection.py',
    'tests/test_native_refactor_chain.py', 'tests/test_native_execution_constraints.py',
    'tests/test_native_intake.py', 'tests/test_native_effect_plans.py',
    'tests/test_native_effect_fields.py', 'tests/test_native_private_items.py',
    'tests/test_conversation_web_items.py', 'tests/test_native_actions.py',
)
NANOBOT_TOOL_TESTS = (
    'tests/test_native_nanobot_tools.py', 'tests/test_native_nanobot_yuque.py',
    'tests/test_nanobot_shared_provider.py', 'tests/test_conversation_adapters.py',
)
PI_TOOL_TESTS = (
    'tests/test_native_pi_tools.py', 'tests/test_pi_sdk_runtime.py',
    'tests/test_pi_shared_payload.py', 'tests/test_pi_server.py',
)


DATABASE_READ_TESTS = (
    'tests/test_native_database_continuity.py',
    'tests/test_native_database_windows.py',
    'tests/test_native_database_history.py', 'tests/test_native_read_groups.py',
    'tests/test_native_database_tools.py', 'tests/test_native_database_exploration.py',
    'tests/test_native_read_routes.py', 'tests/test_native_log_evidence.py',
    'tests/test_database_analytics_extensions.py', 'tests/test_database_project_hours.py',
    'tests/test_database_content.py', 'tests/test_database_closure.py', 'tests/test_database_evidence.py',
)
LOG_REVIEW_TESTS = (
    'tests/test_native_log_evidence.py', 'tests/test_conversation_skills.py',
    'tests/test_conversation_log_followups.py', 'tests/test_conversation_log_contract.py',
)

SHARED_FILE_TESTS = (
    'tests/test_native_file_handoff.py',
    'tests/test_native_nanopi_files.py', 'tests/test_native_delivery.py',
    'tests/test_nanobot_telegram.py', 'tests/test_nanobot_telegram_presentation.py',
    'tests/test_nanobot_telegram_artifacts.py', 'tests/test_telegram_reception_epoch.py',
)

NATIVE_TESTS = {
    'agentbridge/adapters/seeyon_central.py': (
        'tests/test_seeyon_central_workflows.py', 'tests/test_task_plan_transforms.py',
        'tests/test_native_read_contracts.py', 'tests/test_oa_history_selection_plan.py'),
    'agentbridge/core/conversation_database_results.py': DATABASE_READ_TESTS,
    'agentbridge/core/conversation_plan_results.py': (
        'tests/test_native_plans.py', 'tests/test_native_effect_plans.py', 'tests/test_task_plan_runtime.py'),
    'agentbridge/workspace/daily_projection.py': (
        'tests/test_daily_projection.py', 'tests/test_native_daily_selection.py', 'tests/test_workspace_daily_work.py'),
    'agentbridge/workspace/daily_prepare.py': (
        'tests/test_daily_prepare.py', 'tests/test_native_daily_selection.py', 'tests/test_workspace_daily_work.py'),
    'agentbridge/core/task_projections.py': ('tests/test_task_plan_runtime.py', 'tests/test_native_plans.py'),
    'agentbridge/core/transforms.py': (
        'tests/test_task_plan_transforms.py', 'tests/test_daily_projection.py', 'tests/test_oa_history_selection_plan.py'),
    'agentbridge/core/work_log_outcome.py': (
        'tests/test_work_log_guard.py', 'tests/test_native_plans.py', 'tests/test_workspace_daily_work.py'),
    'tests/support/skill_three_host_scenarios.py': (
        'tests/test_skill_three_host_matrix.py', 'tests/test_skill_three_host_telegram.py'),
    'agentbridge/admin/stores.py': ('tests/test_admin_control_plane.py', 'tests/test_central_storage.py'),
    'agentbridge/workspace/stores.py': ('tests/test_workspace.py', 'tests/test_conversation_heads.py',
                                       'tests/test_native_turn_limits.py', 'tests/test_central_storage.py'),
    'agentbridge/core/operations.py': ('tests/test_native_tool_operations.py', 'tests/test_central_service.py'),
    'agentbridge/core/sessions.py': ('tests/test_session_http.py', 'tests/test_central_storage.py'),
    'agentbridge/core/store_transactions.py': ('tests/test_sqlite_pool_and_readonly_fastpaths.py',
                                                'tests/test_native_revalidation.py', 'tests/test_central_storage.py'),
    'agentbridge/core/task_plans.py': ('tests/test_task_plan_store.py', 'tests/test_task_plan_runtime.py'),
    'tests/support/native_autonomy_cases.py': ('tests/test_native_evidence_trials.py', 'tests/test_native_refactor_chain.py'),
    'agentbridge/core/conversation_tool_resources.py': SHARED_TOOL_TESTS,
    'agentbridge/core/conversation_tool_plan_log.py': SHARED_TOOL_TESTS,
    'agentbridge/core/conversation_actions.py': SHARED_TOOL_TESTS,
    'agentbridge/core/conversation_confirmed_read.py': (
        'tests/test_batch_m4_m5_m6_recovery.py', 'tests/test_native_mixed_materials.py',
        'tests/test_conversation_read_groups.py', 'tests/test_conversation_oa_notice.py',
        'tests/test_conversation_oa_pages.py', *SHARED_TOOL_TESTS),
    'agentbridge/core/conversation_read_groups.py': (
        'tests/test_conversation_read_groups.py', 'tests/test_conversation_oa_notice.py', *SHARED_TOOL_TESTS),
    'agentbridge/core/conversation_oa_notice.py': (
        'tests/test_conversation_oa_notice.py', 'tests/test_conversation_read_groups.py', *SHARED_TOOL_TESTS),
    'agentbridge/core/conversation_oa_pages.py': (
        'tests/test_conversation_oa_pages.py', 'tests/test_conversation_read_groups.py', *SHARED_TOOL_TESTS),
    'agentbridge/core/workspace_oa_login.py': (
        'tests/test_workspace_oa_login.py', 'tests/test_conversation_oa_pages.py', 'tests/test_conversation_oa_flow.py'),
    'agentbridge/core/write_authorizations.py': ('tests/test_write_authorizations.py', 'tests/test_native_form_proposals.py'),
    'tests/support/native_actions.py': SHARED_TOOL_TESTS,
    'tests/support/web_items.py': SHARED_TOOL_TESTS,
    'agentbridge/core/telegram_notification_delivery.py': (
        'tests/test_telegram_notification_delivery_v2.py', 'tests/test_host_notification_isolation.py',
        'tests/test_native_private_items.py', 'tests/test_business_watch_notifications.py',
    ),
    'agentbridge/core/conversation_tool_skill_choices.py': SHARED_TOOL_TESTS,
    'agentbridge/core/conversation_compaction.py': (
        'tests/test_conversation_compaction.py', 'tests/test_native_choices.py', 'tests/test_native_progress.py',
    ),
    'agentbridge/core/conversation_tasks.py': ('tests/test_conversation_tasks.py', 'tests/test_native_progress.py'),
    'agentbridge/core/conversation_tool_background.py': ('tests/test_native_background.py', 'tests/test_native_progress.py'),
    'agentbridge/core/conversation_tool_materials.py': ('tests/test_native_mixed_materials.py', *SHARED_TOOL_TESTS),
    'tests/support/legacy_material_offer.py': SHARED_TOOL_TESTS,
    'agentbridge/core/conversation_tool_continuation.py': SHARED_TOOL_TESTS,
    'agentbridge/core/conversation_media_xlsx.py': ('tests/test_native_xlsx.py', 'tests/test_native_media_lookup.py'),
    'agentbridge/workspace/application.py': (
        'tests/test_workspace.py', 'tests/test_workspace_host_dispatch_routing.py',
        'tests/test_batch_m1_m2_m3_recovery.py', 'tests/test_workspace_performance.py',
    ),
    'agentbridge/workspace/dispatch_pipeline.py': (
        'tests/test_native_xlsx.py', 'tests/test_workspace_host_dispatch_routing.py',
        'tests/test_workspace_attachment_text_delivery.py', 'tests/test_workspace_preparation_dispatch.py',
    ),
    'agentbridge/workspace/formatting.py': (
        'tests/test_native_xlsx.py', 'tests/test_workspace.py', 'tests/test_workspace_attachment_text_delivery.py',
    ),
    'agentbridge/core/conversation_web_items.py': SHARED_TOOL_TESTS,
    'agentbridge/core/conversation_tool_evidence.py': SHARED_TOOL_TESTS,
    'agentbridge/core/conversation_tool_revalidation.py': SHARED_TOOL_TESTS,
    'agentbridge/core/conversation_tool_proposal.py': SHARED_TOOL_TESTS,
    'agentbridge/core/conversation_tool_alarm.py': SHARED_TOOL_TESTS,
    'agentbridge/core/conversation_operation_receipt.py': (
        'tests/test_native_tool_operations.py', 'tests/test_native_reports.py', 'tests/test_native_alarm_receipts.py',
    ),
    'agentbridge/core/workspace_media_delivery.py': SHARED_FILE_TESTS,
    'agentbridge/core/conversation_tool_targets.py': SHARED_TOOL_TESTS,
    'agentbridge/core/conversation_tool_display.py': (
        'tests/test_native_form_proposals.py', 'tests/test_native_effect_boundaries.py',
        'tests/test_native_ordered_display.py', 'tests/test_native_direct_delivery.py',
        'tests/test_native_result_isolation.py', 'tests/test_native_workflow_lists.py',
    ),
    'tests/support/native_display.py': (
        'tests/test_native_form_proposals.py', 'tests/test_native_effect_boundaries.py',
        'tests/test_native_ordered_display.py', 'tests/test_native_workflow_lists.py',
    ),
    'agentbridge/adapters/field_dates.py': ('tests/test_native_field_dates.py',),
    'agentbridge/core/conversation_workflow_lists.py': SHARED_TOOL_TESTS,
    'agentbridge/core/conversation_media_tables.py': SHARED_TOOL_TESTS,
    'agentbridge/core/conversation_tool_progress.py': SHARED_TOOL_TESTS,
    'agentbridge/core/conversation_tool_analysis.py': SHARED_TOOL_TESTS,
    'agentbridge/core/conversation_tool_context.py': SHARED_TOOL_TESTS,
    'agentbridge/core/conversation_tool_scope.py': SHARED_TOOL_TESTS,
    'agentbridge/core/conversation_commands.py': (
        'tests/test_native_private_inputs.py', 'tests/test_conversation_task_choices.py',
    ),
    'agentbridge/core/conversation_tool_authoring.py': SHARED_TOOL_TESTS,
    'agentbridge/core/conversation_tool_plans.py': SHARED_TOOL_TESTS,
    'agentbridge/core/conversation_tool_drafts.py': SHARED_TOOL_TESTS,
    'agentbridge/core/conversation_tool_preferences.py': SHARED_TOOL_TESTS,
    'agentbridge/core/conversation_tool_evaluations.py': SHARED_TOOL_TESTS,
    'agentbridge/core/conversation_tool_skill_resources.py': SHARED_TOOL_TESTS,
    'agentbridge/core/skill_job_executor.py': ('tests/test_skill_job_executor.py', 'tests/test_native_evaluations.py'),
    'agentbridge/core/skill_job_queue.py': ('tests/test_skill_job_queue.py', 'tests/test_native_evaluations.py'),
    'agentbridge/core/skill_workbench.py': (
        'tests/test_skill_workbench.py', 'tests/test_native_evaluations.py', 'tests/test_skill_authoring.py',
    ),
    'agentbridge/core/conversation_tool_prepare.py': (
        'tests/test_native_trusted_routes.py', 'tests/test_native_parity.py', 'tests/test_native_trusted.py',
    ),
    'agentbridge/core/conversation_tool_trusted.py': (
        'tests/test_native_trusted.py', 'tests/test_native_trusted_routes.py',
        'tests/test_native_parity.py', 'tests/test_conversation_tasks.py',
    ),
    'agentbridge/core/conversation_media_lookup.py': (
        'tests/test_native_media_lookup.py', 'tests/test_conversation_media.py', 'tests/test_conversation_media_quality.py',
    ),
    'agentbridge/core/conversation_media.py': (
        'tests/test_native_media_lookup.py', 'tests/test_conversation_media.py', 'tests/test_conversation_media_quality.py',
    ),
    'agentbridge/core/conversation_tool_delivery.py': (*SHARED_TOOL_TESTS, *SHARED_FILE_TESTS),
    'agentbridge/core/conversation_tool_resume.py': SHARED_TOOL_TESTS,
    'agentbridge/core/conversation_tool_links.py': SHARED_TOOL_TESTS,
    'agentbridge/core/conversation_tool_files.py': ('tests/test_native_files.py', 'tests/test_native_delivery.py'),
    'agentbridge/core/endpoint_instances.py': (
        'tests/test_native_six_endpoints.py', 'tests/test_native_cross_endpoint.py',
        'tests/test_native_workspace_read_cost.py', 'tests/test_conversation_pages.py',
    ),
    'agentbridge/core/conversation_watch_compat.py': (
        'tests/test_native_watch_history_order.py', 'tests/test_native_watches.py',
        'tests/test_native_workspace_read_cost.py',
    ),
    'agentbridge/core/conversation_tool_watches.py': (
        'tests/test_native_watch_history_order.py', 'tests/test_native_restricted_actions.py',
        'tests/test_native_watches.py', 'tests/test_business_watches.py', 'tests/test_business_watch_service.py',
    ),
    'agentbridge/core/conversation_tool_reports.py': (*DATABASE_READ_TESTS, 'tests/test_native_reports.py'),
    'agentbridge/database/reports.py': (
        'tests/test_database_report_skill_access.py', 'tests/test_native_reports.py', 'tests/test_database_closure.py',
    ),
    'agentbridge/core/document_downloads.py': ('tests/test_document_downloads.py', 'tests/test_native_delivery.py'),
    'agentbridge/workspace/nanobot_gateway.py': SHARED_FILE_TESTS,
    'integrations/nanobot-agentbridge/nanobot_agentbridge/telegram.py': SHARED_FILE_TESTS,
    'integrations/nanobot-agentbridge/nanobot_agentbridge/telegram_reception.py': SHARED_FILE_TESTS,
    'integrations/nanobot-agentbridge/nanobot_agentbridge/telegram_files.py': SHARED_FILE_TESTS,
    'agentbridge/database/content.py': DATABASE_READ_TESTS,
    'agentbridge/database/independent.py': DATABASE_READ_TESTS,
    'agentbridge/core/conversation_tool_database.py': DATABASE_READ_TESTS,
    'agentbridge/core/conversation_tool_operations.py': (
        'tests/test_native_tool_operations.py', 'tests/test_native_read_groups.py',
    ),
    'agentbridge/core/conversation_tool_field.py': ('tests/test_native_tool_field.py', 'tests/test_native_read_routes.py'),
    'agentbridge/core/conversation_tool_field_projection.py': ('tests/test_native_tool_field.py',),
    'agentbridge/core/conversation_tool_oa.py': ('tests/test_native_tool_oa.py', 'tests/test_native_read_routes.py'),
    'agentbridge/core/conversation_tool_oa_results.py': ('tests/test_native_tool_oa.py',),
    'agentbridge/core/conversation_skills.py': LOG_REVIEW_TESTS,
    'agentbridge/core/conversation_log_followups.py': LOG_REVIEW_TESTS,
    'agentbridge/core/skill_turn.py': (*LOG_REVIEW_TESTS, 'tests/test_python_skill_turn.py'),
    'agentbridge/workspace/server.py': ('tests/test_workspace.py', 'tests/test_database_evidence.py'),
    'agentbridge/workspace/projections.py': ('tests/test_workspace.py', 'tests/test_database_evidence.py'),
    'agentbridge/core/conversation_tool_catalog.py': SHARED_TOOL_TESTS,
    'agentbridge/core/conversation_tool_store.py': (
        *SHARED_TOOL_TESTS, 'tests/test_conversation_mirrors.py', 'tests/test_conversation_terminal_delivery.py',
    ),
    'agentbridge/core/conversation_tools.py': (*SHARED_TOOL_TESTS, 'tests/test_conversation_proposals.py'),
    'agentbridge/adapters/yuque_content.py': (
        'tests/test_yuque_adapter.py', 'tests/test_yuque_read_extensions.py', 'tests/test_native_tool_yuque.py',
    ),
    'agentbridge/core/conversation_tool_yuque.py': (
        *SHARED_TOOL_TESTS, 'tests/test_native_yuque_binding.py', 'tests/test_yuque_adapter.py',
        'tests/test_yuque_read_extensions.py', 'tests/test_native_openclaw_yuque.py',
    ),
    'agentbridge/mcp/central.py': (
        'tests/test_central_mcp.py', 'tests/test_central_mcp_cli.py', 'tests/test_mcp_presentation.py',
        'tests/test_native_openclaw_yuque.py', 'tests/test_native_six_endpoints.py',
    ),
    'integrations/nanobot-agentbridge/nanobot_agentbridge/native_provider.py': NANOBOT_TOOL_TESTS,
    'integrations/nanobot-agentbridge/nanobot_agentbridge/native_turn.py': (*NANOBOT_TOOL_TESTS, *PI_TOOL_TESTS),
    'integrations/nanobot-agentbridge/nanobot_agentbridge/shared_conversation.py': (
        *NANOBOT_TOOL_TESTS, *PI_TOOL_TESTS, 'tests/test_native_database_exploration.py',
    ),
    'integrations/nanobot-agentbridge/nanobot_agentbridge/worker.py': (
        *NANOBOT_TOOL_TESTS, 'tests/test_nanobot_worker_library.py', 'tests/test_nanobot_release_workspace.py',
    ),
    'integrations/pi-agentbridge/pi_agentbridge/runtime.py': PI_TOOL_TESTS,
    'integrations/pi-agentbridge/pi_agentbridge/worker.mjs': PI_TOOL_TESTS,
    'tests/support/native_evidence_trials.py': ('tests/test_native_evidence_trials.py',),
    'tests/support/native_tool_scenarios.py': (*SHARED_TOOL_TESTS, 'tests/test_native_yuque_binding.py'),
    'tests/support/native_openclaw_yuque.mjs': ('tests/test_native_openclaw_yuque.py',),
    'scripts/native/host_scope.py': ('tests/test_native_host_qualification.py', 'tests/test_pi_native_publish.py'),
    'scripts/native/host_observation.py': HOST_QUALIFICATION_TESTS,
    'scripts/native/host_qualification.py': HOST_QUALIFICATION_TESTS,
    'tests/support/host_release_echo.py': HOST_QUALIFICATION_TESTS,
    'tests/support/openclaw_release_workspace.py': ('tests/test_openclaw_release_workspace.py', 'tests/test_host_release_echo.py'),
    'tests/support/nanobot_release_workspace.py': ('tests/test_nanobot_release_workspace.py', 'tests/test_host_release_echo.py'),
    'scripts/native/cli.py': ('tests/test_native_maintenance.py', 'tests/test_native_changed_validation.py',
                              'tests/test_native_predecessor.py', 'tests/test_native_release_timing.py'),
    'scripts/native/validation.py': ('tests/test_native_changed_validation.py',),
    'scripts/native/acceptance.py': ('tests/test_native_maintenance.py',),
    'scripts/native/publish.py': ('tests/test_native_maintenance.py', 'tests/test_native_gateway_maintenance.py',
                                  'tests/test_pi_native_publish.py', 'tests/test_native_predecessor.py',
                                  'tests/test_native_publish_progress.py', 'tests/test_native_host_qualification.py'),
    'scripts/native/publish_progress.py': ('tests/test_native_publish_progress.py',),
    'scripts/native/release_timing.py': ('tests/test_native_release_timing.py',),
    'deploy/release-policy.json': ('tests/test_release_policy.py',),
    'scripts/native/pi_qualification_inputs.py': ('tests/test_pi_native_publish.py',),
    'scripts/native/pi_release.py': ('tests/test_pi_native_publish.py', 'tests/test_pi_same_release.py'),
    'scripts/native/pi_local.py': ('tests/test_pi_native_local.py',),
    'scripts/native/nanobot_release.py': ('tests/test_nanobot_native_publish.py',),
    'scripts/native/nanobot_remote.py': ('tests/test_nanobot_native_publish.py', 'tests/test_pi_native_publish.py'),
    'scripts/agentbridge_release.py': ('tests/test_release_transaction.py',),
    'scripts/agentbridge_artifact.py': ('tests/test_release_artifact.py',),
    'scripts/validation_plan.py': ('tests/test_validation_plan.py', 'tests/test_ci_validation.py'),
    'scripts/native/openclaw_plugin.py': ('tests/test_openclaw_plugin_release.py', 'tests/test_native_maintenance.py'),
    'scripts/ci_validation.py': ('tests/test_ci_validation.py',),
    'scripts/ci_validation_plan.py': ('tests/test_ci_validation_plan.py',),
    'agentbridge/core/conversations.py': (
        'tests/test_conversation_turns.py',
        'tests/test_conversation_heads.py',
        'tests/test_conversation_directory.py',
        'tests/test_conversation_boundaries.py',
        'tests/test_conversation_pages.py',
    ),
    'agentbridge/core/conversation_decisions.py': (
        'tests/test_conversation_turns.py',
        'tests/test_conversation_boundaries.py',
        'tests/test_conversation_skill_context.py',
        'tests/test_conversation_opinions.py',
        'tests/test_conversation_memory.py',
    ),
    'agentbridge/core/conversation_document_evidence.py': (
        'tests/test_conversation_documents.py',
        'tests/test_conversation_document_output.py',
        'tests/test_conversation_boundaries.py',
    ),
    'agentbridge/core/conversation_document_scope.py': (
        'tests/test_conversation_documents.py',
        'tests/test_conversation_boundaries.py',
        'tests/test_conversation_document_output.py',
    ),
    'agentbridge/core/conversation_execution.py': (
        'tests/test_conversation_cards.py',
        'tests/test_conversation_controlled_actions.py',
        'tests/test_conversation_lifecycle.py',
    ),
    'agentbridge/core/conversation_facts.py': (
        'tests/test_conversation_fact_semantics.py',
        'tests/test_conversation_fact_scope.py',
        'tests/test_conversation_compaction.py',
    ),
    'agentbridge/core/conversation_inbox.py': (
        'tests/test_conversation_heads.py',
        'tests/test_conversation_terminal_delivery.py',
        'tests/test_telegram_oa_reentry.py',
    ),
    'agentbridge/core/conversation_intent.py': (
        'tests/test_conversation_intent_isolation.py',
        'tests/test_conversation_boundaries.py',
        'tests/test_conversation_documents.py',
        'tests/test_conversation_quality.py',
    ),
    'agentbridge/core/conversation_log_evidence.py': (
        'tests/test_conversation_log_contract.py',
        'tests/test_conversation_log_followups.py',
        'tests/test_conversation_log_source_history.py',
    ),
    'agentbridge/core/conversation_login.py': (
        'tests/test_conversation_oa_flow.py',
        'tests/test_conversation_tasks.py',
    ),
    'agentbridge/core/conversation_media_consent.py': (
        'tests/test_conversation_media.py',
        'tests/test_conversation_media_quality.py',
    ),
    'agentbridge/core/conversation_media_exact.py': (
        'tests/test_conversation_media.py',
        'tests/test_conversation_media_quality.py',
    ),
    'agentbridge/core/conversation_media_worker.py': (
        'tests/test_conversation_media_quality.py',
        'tests/test_conversation_media.py',
    ),
    'agentbridge/core/conversation_notifications.py': (
        'tests/test_conversation_terminal_delivery.py',
        'tests/test_conversation_heads.py',
        'tests/test_conversation_mirrors.py',
    ),
    'agentbridge/core/conversation_opinion_facts.py': (
        'tests/test_conversation_opinion_text.py',
        'tests/test_conversation_opinions.py',
    ),
    'agentbridge/core/conversation_resume.py': (
        'tests/test_conversation_lifecycle.py',
        'tests/test_conversation_tasks.py',
        'tests/test_conversation_cards.py',
    ),
    'agentbridge/core/conversation_skill_logs.py': (
        'tests/test_conversation_log_contract.py',
        'tests/test_conversation_log_followups.py',
        'tests/test_conversation_log_source_history.py',
        'tests/test_conversation_skills.py',
    ),
    'agentbridge/core/conversation_task_cancellation.py': (
        'tests/test_conversation_lifecycle.py',
        'tests/test_conversation_task_choices.py',
        'tests/test_conversation_controlled_actions.py',
    ),
    'agentbridge/core/conversation_task_focus.py': (
        'tests/test_conversation_presentation.py',
        'tests/test_conversation_task_choices.py',
        'tests/test_conversation_opinions.py',
        'tests/test_telegram_oa_reentry.py',
    ),
    'agentbridge/core/conversation_task_import.py': (
        'tests/test_conversation_business_views.py',
        'tests/test_conversation_tasks.py',
    ),
    'agentbridge/core/conversation_task_scope.py': (
        'tests/test_conversation_business_views.py',
        'tests/test_conversation_oa_selection.py',
    ),
    'agentbridge/core/conversation_task_views.py': (
        'tests/test_conversation_business_views.py',
        'tests/test_conversation_terminal_delivery.py',
        'tests/test_conversation_cards.py',
    ),
    'agentbridge/core/conversation_web_views.py': (
        'tests/test_conversation_presentation.py',
        'tests/test_conversation_boundaries.py',
        'tests/test_conversation_pages.py',
    ),
    'tests/support/conversation_acceptance_manifest.py': (
        'tests/test_conversation_acceptance_manifest.py',
    ),
    'agentbridge/core/business_watch_authority.py': (
        'tests/test_business_watch_service.py', 'tests/test_business_watch_notifications.py',
        'tests/test_business_watch_delivery_races.py', 'tests/test_native_watches.py',
    ),
    'tests/watch_recipients.py': (
        'tests/test_business_watch_notifications.py', 'tests/test_business_watch_delivery_races.py',
    ),
    'integrations/openclaw-agentbridge/lib/agentbridge-tools.json': (
        'tests/test_openclaw_tool_catalog.py', 'tests/test_business_watch_mcp.py',
    ),
    **{f'integrations/nanobot-agentbridge/nanobot_agentbridge/{part}.py': (
        'tests/test_nanobot_business_watch.py', 'tests/test_pi_workspace_notifications.py',
        'tests/test_telegram_notification_delivery_v2.py', 'tests/test_native_nanopi_files.py',
    ) for part in ('notifications', 'watch_actions', 'watch_delivery')},
    'tests/support/nanobot_watch_tool_probe.py': ('tests/test_nanobot_business_watch.py',),
    'tests/support/conversation_upgrade.py': (
        'tests/test_conversation_fact_scope.py', 'tests/test_conversation_fact_semantics.py',
    ),
    **{f'tests/support/conversation_matrix_{part}.py': (
        'tests/test_conversation_matrix_coverage.py', 'tests/test_conversation_matrix_handoff.py',
        'tests/test_native_cross_endpoint.py',
        'tests/test_native_six_endpoints.py', 'tests/test_native_result_isolation.py',
    ) for part in ('authority', 'directions', 'handoff', 'receipts')},
}


def test_run(argv, **kwargs):
    # Fixture sessions use an isolated ephemeral key.
    # Never inherit a production session key into a test suite.
    with tempfile.TemporaryDirectory(prefix='agentbridge-native-tests-') as folder:
        directory = Path(folder).resolve()
        key = directory / 'session.key'
        key.write_bytes(os.urandom(32))
        key.chmod(0o600)
        env = {**os.environ, 'AGENTBRIDGE_SESSION_KEY_FILE': str(key),
               'TMPDIR': str(directory)}
        log = Path.home() / '.local/state/agentbridge/maintenance' / ('native-test-' + uuid.uuid4().hex + '.json')
        return run(argv, env=env, diagnostics=log, **kwargs)


def _git_output(root, *args):
    metadata = root / ('.gitrepo' if (root / '.gitrepo').exists() else '.git')
    return subprocess.check_output(
        ['git', f'--git-dir={metadata}', f'--work-tree={root}', *args],
        cwd=root, stderr=subprocess.DEVNULL,
    ).decode('utf-8')


def _changed_files(root, ref):
    try:
        base = _git_output(root, 'rev-parse', '--verify', '--end-of-options', f'{ref}^{{commit}}').strip()
        head = _git_output(root, 'rev-parse', '--verify', 'HEAD^{commit}').strip()
    except subprocess.CalledProcessError:
        raise ValueError('The comparison base and HEAD must resolve to commits') from None

    try:
        _git_output(root, 'merge-base', '--is-ancestor', base, head)
    except subprocess.CalledProcessError:
        raise ValueError('The comparison base must be an ancestor of HEAD') from None

    # A staged change can be undone in the working tree. Inspect each layer so
    # the candidate being prepared in the index is never hidden by cancellation.
    diff = ('diff', '--no-ext-diff', '--no-renames', '--ignore-submodules=none', '--raw', '-z')
    try:
        if _git_output(root, 'ls-files', '--unmerged', '-z'):
            raise ValueError('Resolve unmerged paths before running --changed')
        committed = ci_validation_plan.parse_raw_diff(_git_output(root, *diff, base, head, '--'))
        staged = ci_validation_plan.parse_raw_diff(_git_output(root, *diff, '--cached', head, '--'))
        working = ci_validation_plan.parse_raw_diff(_git_output(root, *diff, '--'))
        untracked = _git_output(root, 'ls-files', '--others', '--exclude-standard', '-z')
        working += [(path, False) for path in untracked.split('\0') if path]
    except (subprocess.CalledProcessError, UnicodeDecodeError):
        raise ValueError('Cannot read the complete Git changes for this checkout') from None
    changes = committed + staged + working
    paths = sorted({path for path, _ in changes})
    regular_edits = set(paths) - {path for path, regular in changes if not regular}
    unaligned = sorted({path for path, _ in staged} & {path for path, _ in working})
    return base, head, paths, regular_edits, bool(staged or working), unaligned


def _development_checks(root, paths, output):
    """Select useful local tests. The release and independent CI plans stay authoritative."""
    python_tests, node_tests, packages, unmapped = set(), set(), set(), []
    for name in paths:
        path = Path(name)
        file = root / path
        if name in {'README.md', 'AGENTS.md'} or (name.startswith('docs/') and path.suffix == '.md'):
            python_tests.add('tests/test_documentation.py')
            continue
        # A removed tool module has no remaining per-file mapping. Run the entire shared suite.
        if (not file.exists() and not file.is_symlink() and path.parent == Path('agentbridge/core')
                and path.match('conversation_tool_*.py')):
            python_tests.update(SHARED_TOOL_TESTS)
            continue
        if not file.is_file() or file.resolve() != file:
            unmapped.append(name)
            continue
        if path.parent == Path('tests') and path.name.startswith('test_') and path.suffix == '.py':
            python_tests.add(name)
        elif name in WORKSPACE_NODE:
            node_tests.add(name)
        elif name == 'tests/support/fake_gateway_websocket.mjs':
            node_tests.add('tests/test_workspace_gateway_client.mjs')
            python_tests.add('tests/test_workspace_gateway_observation.py')
        elif name.startswith('agentbridge/workspace/static/') and path.suffix in {'.js', '.mjs', '.html', '.css'}:
            node_tests.update(p for p in WORKSPACE_NODE if p.startswith('tests/test_workspace_'))
        elif name.startswith('agentbridge/admin/static/') and path.suffix in {'.js', '.mjs', '.html', '.css'}:
            node_tests.add('tests/test_admin_modules.mjs')
        elif name.startswith('integrations/openclaw-agentbridge/') and (
                path.suffix in {'.js', '.mjs'} or path.name in {'README.md', 'openclaw.plugin.json'}):
            packages.add('openclaw-agentbridge')
            if path.name.startswith('conversation') or path.name == 'openclaw.plugin.json':
                python_tests.add('tests/test_native_openclaw_yuque.py')
        elif name.startswith('integrations/mcp-app/') and path.suffix in {'.ts', '.js', '.mjs', '.html', '.css'}:
            packages.add('mcp-app')
        elif name.startswith('agentbridge/business_skills/') and path.suffix in {'.json', '.md'}:
            python_tests.add('tests/test_business_skills.py')
        elif name in NATIVE_TESTS:
            python_tests.update(NATIVE_TESTS[name])
        elif path.suffix == '.py' and path.parts[0] in {'agentbridge', 'integrations', 'scripts'}:
            # Host packages have their own test namespace. Generic filenames such as
            # server.py must not accidentally select another component's server suite.
            if path.parts[0] == 'integrations':
                prefix = path.parts[1].split('-')[0]
                candidates = [f'tests/test_{prefix}_{path.stem}.py']
            else:
                candidates = [f'tests/test_{path.stem}.py', f'tests/test_{path.parent.name}_{path.stem}.py']
            matches = [p for p in candidates if (root / p).is_file() and (root / p).resolve() == root / p]
            if matches:
                python_tests.update(matches)
            else:
                unmapped.append(name)
        else:
            unmapped.append(name)

    stages = []
    if python_tests:
        report = f'{output}/pytest.xml'
        stages.append({'id': 'python-development', 'report': report, 'reportKind': 'junit',
                       'command': [sys.executable, '-m', 'pytest', '-q', *ci_validation.CI_PYTEST_SCOPE,
                                   f'--junitxml={report}', *sorted(python_tests)]})
    if node_tests:
        report = f'{output}/node.xml'
        stages.append({'id': 'node-development', 'report': report, 'reportKind': 'junit',
                       'command': ['node', '--test', '--test-reporter=junit',
                                   f'--test-reporter-destination={report}', *sorted(node_tests)]})
    for package in sorted(packages):
        commands = ['test', 'pack:check'] if package == 'openclaw-agentbridge' else ['test', 'check', 'build']
        for command in commands:
            stages.append({'id': f'{package}-{command}', 'cwd': f'integrations/{package}',
                           'command': ['npm', 'run', command]})
    return stages, sorted(python_tests | node_tests), unmapped


def _validate_changed(root, ref):
    base, head, paths, regular_edits, dirty, unaligned = _changed_files(root, ref)
    result = {'mode': 'changed', 'baseCommit': base, 'headCommit': head, 'changedPaths': paths,
              'stages': [], 'formalReceipt': False, 'businessWrites': 0}
    if not paths:
        return {**result, 'status': 'no_changes', 'reason': 'No changed files; no tests were run'}
    if unaligned:
        return {**result, 'status': 'needs_alignment', 'unalignedPaths': unaligned,
                'reason': 'Staged and working-tree versions differ for these paths; align them or '
                          'validate an isolated committed candidate'}

    profile = ci_validation_plan.classify(paths, regular_edits=regular_edits, root=root)
    result['profile'] = profile
    output = f'output/development-validation/{uuid.uuid4().hex}'
    if profile == 'full':
        stages, tests, unmapped = _development_checks(root, paths, output)
        result.update(selectedTests=tests, unmappedPaths=unmapped, releaseValidation='full')
        if unmapped and all(t == 'tests/test_documentation.py' for t in tests) and not any(
                s.get('cwd') for s in stages):
            return {**result, 'status': 'full_required',
                    'reason': 'Choose targeted tests for unmapped paths during development; run Full on the release candidate'}
        result['profile'] = 'development'
        stages.append({'id': 'public-content', 'command': [sys.executable, 'scripts/check_public_content.py']})
    else:
        stages = ci_validation.ci_stages(profile, root, output=output)
    for stage in stages:
        if stage['id'] == 'public-content':
            stage['command'] = [*stage['command'], '--worktree']
    if dirty and any(stage['id'] == 'installed-wheel' for stage in stages):
        stages = [stage for stage in stages if stage['id'] != 'installed-wheel']
        result['deferredChecks'] = {'installed-wheel': 'Wheel validation requires a clean, committed candidate'}
    log_dir = Path.home() / '.local/state/agentbridge/maintenance'
    log_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', dir=log_dir, prefix='changed-', suffix='.log', delete=False) as log:
        try:
            ci_validation.run_stages(stages, root, stream=log)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            raise RuntimeError(f'Changed-file checks failed; inspect {log.name}') from None
    status = 'full_required' if result.get('unmappedPaths') else 'succeeded'
    return {**result, 'status': status, 'stages': [stage['id'] for stage in stages],
            'outputDirectory': output, 'diagnosticLog': log.name}


def validate(*, full=False, tests=(), plugin=False, changed=False, base=None):
    python = sys.executable
    if sys.version_info < (3, 12):
        raise ValueError('Python 3.12+ is required')
    if base is not None and not changed:
        raise ValueError('--base requires --changed')
    if changed and (full or tests or plugin):
        raise ValueError('--changed cannot be combined with --full, --test or --plugin')
    if changed:
        return _validate_changed(ROOT, base if base is not None else 'HEAD')
    if full:
        run([python, ROOT / 'scripts/validation_plan.py', 'full', '--root', ROOT], timeout=7200)
    elif tests:
        paths = [(ROOT / p).resolve() for p in tests]
        if any(not p.is_relative_to(ROOT) or not p.is_file() for p in paths):
            raise ValueError('Tests must be files inside the repository')
        test_run([python, '-m', 'pytest', '-q', *paths], timeout=3600)
    elif not plugin:
        raise ValueError('Targeted validation requires tests or --plugin')
    if plugin and not full:
        location = ROOT / 'integrations/openclaw-agentbridge'
        run(['npm', 'test'], cwd=location, timeout=1800)
        run(['npm', 'run', 'pack:check'], cwd=location)
    return {'status': 'succeeded', 'mode': 'full' if full else 'targeted',
            'formalReceipt': full, 'businessWrites': 0}
