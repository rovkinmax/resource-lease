"""Lease and cleanup failures."""


class LeaseError(ValueError):
    """A rejected request or a backend failure with completed cleanup."""


class QuarantineError(LeaseError):
    """Resource teardown is uncertain; retain its physical interlock."""
