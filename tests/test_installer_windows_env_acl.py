"""The Windows installer protects the target before publishing new .env values."""

from pathlib import Path

import pytest
from test_installer_windows import home as home
from test_installer_windows import needs_pwsh
from test_installer_windows_hardening import backup_dir, make_repo, run_strict


@needs_pwsh
@pytest.mark.parametrize("reject_acl", [False, True])
def test_env_target_acl_is_set_before_and_after_replacement(
    tmp_path: Path, home: dict[str, str], reject_acl: bool
):
    repo = make_repo(tmp_path, "FIXTURE=kept\nAPP_UI_TOKEN=\n")
    target = repo / ".env"
    original = target.read_bytes()
    home["FIXTURE_ACL_REFUSED"] = str(int(reject_acl))
    body = f"""
$ErrorView = 'NormalView'
$script:RepoDir = '{repo}'
$target = Join-Path $script:RepoDir '.env'
$originalSetter = (Get-Command Set-HealthOSPrivateAcl).ScriptBlock
function Set-HealthOSPrivateAcl {{
    param([string]$Path, [switch]$Directory)
    if ($Path -eq $target) {{
        $hasNewValue = [IO.File]::ReadAllText($target).Contains('fixture-updated-value')
        Write-Output "target-acl:new-content=$hasNewValue"
        if ($env:FIXTURE_ACL_REFUSED -eq '1') {{ throw "Fixture denied private ACL for $Path" }}
    }} elseif ((Split-Path -Leaf $Path) -like '.env.install-*') {{
        Write-Output 'temporary-acl'
    }}
    & $originalSetter -Path $Path -Directory:$Directory
}}
Read-EnvLines
Set-EnvSecret 'APP_UI_TOKEN' 'fixture-updated-value'
Write-EnvFile
"""
    result = run_strict(tmp_path, home, body)
    calls = [line for line in result.stdout.splitlines() if "-acl" in line]
    if reject_acl:
        assert result.returncode == 1
        assert f"Fixture denied private ACL for {target}" in result.stderr
        assert calls == ["target-acl:new-content=False"]
        assert target.read_bytes() == original
        assert not backup_dir(home).exists() and not list(repo.glob(".env.install-*"))
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert calls == [
            "target-acl:new-content=False",
            "temporary-acl",
            "target-acl:new-content=True",
        ]
        assert "APP_UI_TOKEN=fixture-updated-value" in target.read_text()
