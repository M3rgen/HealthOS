"""Deployment entry point for the packaged HealthOS supervisor."""

from app.cli.plugin_supervisor import main
from app.cli.plugin_supervisor import mark_safe_boot as mark_safe_boot
from app.cli.plugin_supervisor import supervise as supervise

if __name__ == "__main__":
    raise SystemExit(main())
