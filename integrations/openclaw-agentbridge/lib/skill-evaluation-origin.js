// This metadata comes from the authenticated host context, never tool arguments.
export function skillEvaluationOriginMeta(router, context, identity, tool, params) {
  if (tool !== 'agentbridge_skill_authoring' || params?.action !== 'evaluate') return {};
  const session = context?.sessionKey;
  const endpoint = router.endpointKeyForSession?.(session);
  const workspace = typeof session === 'string' && /^agent:[^:]+:agentbridge-workspace:direct:/i.test(session);
  const telegram = typeof session === 'string' && /^agent:[^:]+:telegram:(?:direct|dm):[^:]+$/i.test(session)
    && identity?.binding?.channel === 'telegram';
  if ((!workspace && !telegram) || typeof endpoint !== 'string' || !endpoint || endpoint.length > 768
      || session.length > 1024) throw new Error('SKILL_EVALUATION_ORIGIN_REQUIRED');
  return {'io.agentbridge/skill-evaluation-origin': {
    channel: workspace ? 'workspace' : 'telegram', endpointKey: endpoint, conversationRef: session,
  }};
}
