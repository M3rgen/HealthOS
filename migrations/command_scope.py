"""Identify the Alembic commands that use the online migration environment."""


def alembic_command_name(plan: object) -> str:
    # The CLI and Python API both pass the command's planning callback.
    if getattr(plan, "__module__", None) != "alembic.command":
        return ""
    return getattr(plan, "__qualname__", "").partition(".")[0]
