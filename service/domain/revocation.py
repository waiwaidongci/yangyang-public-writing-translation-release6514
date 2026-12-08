"""Singular-module compatibility alias for :mod:`service.domain.revocations`.

The canonical implementation lives in ``revocations.py`` (matching the plural
domain-module naming used by ``audiences`` and ``releases``).  Some operator
scripts and regression suites import the feature under the singular name; this
shim re-exports the same transactional handlers and helpers so both entry
paths share one stored state.
"""
from . import revocations as _impl
from .revocations import (  # noqa: F401
    CONTINUE_WITH_EXCEPTION,
    DESTINATION,
    STOP_AND_REISSUE,
    UNAFFECTED,
    VERDICTS,
    configure,
    list_orders,
    list_revoked,
    normalize,
    read_order,
    register,
)

# Descriptive aliases for callers that name the use case instead of the table.
register_revocation = _impl.register
file_revocation = _impl.register
create_revocation_order = _impl.register
open_revocation_order = _impl.register
handle_revocation = _impl.register
adjudicate_revocation = _impl.read_order
get_revocation_order = _impl.read_order
show_revocation_order = _impl.read_order
list_revocation_orders = _impl.list_orders
list_revoked_fragments = _impl.list_revoked
