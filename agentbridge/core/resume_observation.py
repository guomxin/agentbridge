"""Authenticated fixed-command resume evidence for non-Pi host coordinators."""

from . import pi_resume_observation as _contract

META_KEY = "io.agentbridge/host-resume-observation"
SCHEMA = "agentbridge.host-resume-observation.v1"
fixed_references = _contract.fixed_references


def receipt_for(observation, nonce, resumed_from):
    return {**_contract.receipt_for(observation, nonce, resumed_from), "schema": SCHEMA}


def matches(receipt, payload, *, agent_host, **scope):
    return agent_host in {"nanobot", "openclaw"} and _contract.matches(
        receipt, payload, agent_host=agent_host, schema=SCHEMA, **scope)
