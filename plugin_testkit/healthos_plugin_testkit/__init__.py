"""Developer-only local fixtures for HealthOS API-1 plugins.

The kit reuses host code from the installed HealthOS wheel, and both can carry the same version
string while coming from different builds. Importing the kit therefore checks first that the host
has the helpers this kit calls, and stops with one fixed instruction if it does not, instead of a
bare ImportError from somewhere inside the kit."""

from importlib import import_module

# The host helpers this kit needs that an earlier HealthOS build of the same version lacks.
HOST_REQUIREMENTS = (
    ("app.core.plugin_result_evidence", ("holds_issued_evidence", "evidence_refusal")),
)
HOST_MISMATCH = (
    "healthos-plugin-testkit needs the HealthOS wheel built from the same checkout; the installed "
    "HealthOS lacks host helpers this kit uses. Upgrade both together: in that HealthOS checkout "
    "run `python -m pip install --force-reinstall . ./plugin_testkit` (forced because both builds "
    "can carry the same version)."
)


def _require_matching_host() -> None:
    for module_name, names in HOST_REQUIREMENTS:
        try:
            module = import_module(module_name)
        except ImportError:
            raise ImportError(HOST_MISMATCH) from None
        if not all(hasattr(module, name) for name in names):
            raise ImportError(HOST_MISMATCH)


_require_matching_host()
