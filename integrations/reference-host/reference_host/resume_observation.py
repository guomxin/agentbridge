"""Independent validator of the fixed-command host resume receipt."""

from . import pi_resume_observation as _contract

META_KEY = "io.agentbridge/host-resume-observation"
SCHEMA = "agentbridge.host-resume-observation.v1"


def matches(receipt, payload, *, agent_host, **scope):
    return agent_host in {"nanobot", "openclaw"} and _contract.matches(
        receipt, payload, agent_host=agent_host, schema=SCHEMA, **scope)
