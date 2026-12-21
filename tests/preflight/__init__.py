"""Preflight checks for the rhoai-in-kind Kind cluster and RHOAI deployment.

Markers:
    static:  fast offline preflight checks requiring no cluster
    cluster: live Kind cluster preflight checks
    dspa:    full DataSciencePipelinesApplication reconciliation preflight check
    level1:  Kind-specific shim, Kyverno policy, Gateway API, and test-fixture plumbing checks
    level2:  OpenShift simulation contract checks
    level3:  fast RHOAI functional and product contract checks
"""
