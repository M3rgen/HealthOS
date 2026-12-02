"""Check licence coverage and contact details for shipped assets."""

import re
from pathlib import Path

PUBLIC = Path(__file__).resolve().parents[1] / "frontend" / "public"
MODELS = PUBLIC / "models"
LICENCE = MODELS / "LICENSE.md"
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def test_every_body_model_is_listed_in_the_licence():
    mentioned = set(re.findall(r"[\w.<>-]+\.glb\b", LICENCE.read_text(encoding="utf-8")))
    missing = []
    for model in sorted(MODELS.rglob("*.glb")):
        pattern = re.sub(r"\.[0-9a-f]{8}(?=\.glb$)", ".<hash>", model.name)
        if model.name not in mentioned and pattern not in mentioned:
            missing.append(model.relative_to(MODELS).as_posix())
    assert not missing, f"Models missing from LICENSE.md: {missing}"


def test_public_markdown_and_text_files_have_no_email_addresses():
    documents = sorted([*PUBLIC.rglob("*.md"), *PUBLIC.rglob("*.txt")])
    # Retina WebP filenames contain @ and a suffix, so they also match the email pattern.
    retina_assets = {asset.name for asset in PUBLIC.rglob("*@2x.webp") if asset.is_file()}
    locations = [
        f"{document.relative_to(PUBLIC)}:{number}"
        for document in documents
        for number, line in enumerate(document.read_text(encoding="utf-8").splitlines(), start=1)
        if any(match[0] not in retina_assets for match in EMAIL.finditer(line))
    ]
    assert not locations, f"Email addresses in public documents: {locations}"


def test_body_model_licence_is_mit():
    notice = LICENCE.read_text(encoding="utf-8")
    assert re.search(r"\bMIT\b", notice)
    assert not re.search(r"NonCommercial|BY-NC", notice, re.IGNORECASE)
