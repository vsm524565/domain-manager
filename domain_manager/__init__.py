"""Domain Manager: standalone website and domain monitoring manager.

Contracts: docs/architecture.md and docs/api-contract.md.
"""

__version__ = "0.1.0.dev1"

# What is implemented, reported truthfully to clients (api-contract.md §5).
# Each flag changes only when the feature exists and is verified.
CAPABILITIES = {
    "monitoring_active": False,
    "delivery": False,
    "hostname_activation": False,
    "purge": False,
}
