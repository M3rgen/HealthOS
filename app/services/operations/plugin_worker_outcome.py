"""Worker failure whose durable outcome requires reconciliation by the caller."""

from app.core import plugin_dispatch_errors

OutcomeUnknown = plugin_dispatch_errors.OutcomeUnknown
