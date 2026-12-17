"""The six workers. Importing this package registers every job handler."""

from intellitech.bots import (  # noqa: F401
    accounting_bot,
    document_bot,
    email_bot,
    monitoring_bot,
    orchestrator,
    secretary_bot,
)
