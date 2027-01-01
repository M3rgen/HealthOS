<#
HealthOS installer for Windows 10/11 with Docker Desktop (WSL 2 backend).
Windows PowerShell 5.1 and PowerShell 7. The Windows counterpart of install.sh: same options,
same questions, same .env rules.

  irm https://raw.githubusercontent.com/M3rgen/HealthOS/v0.3.1.1/install.ps1 | iex
  & ([scriptblock]::Create((irm https://raw.githubusercontent.com/M3rgen/HealthOS/v0.3.1.1/install.ps1))) -Ref main
  powershell -ExecutionPolicy Bypass -File .\install.ps1 [-DryRun] [-Help]

A bootstrap clones the release tag of this installer (v0.3.1.1 here); -Ref main follows main.

Safety: .env is never overwritten (a copy goes to %LOCALAPPDATA%\HealthOS\env-backups first,
readable only by you, and existing secrets are never replaced), no volume, backup or file is
ever deleted, `docker compose down -v` is never run. Running it again is safe. Exit codes: 0 ok,
1 a step failed, 2 bad arguments or unsupported environment.

This file is ASCII-only (Windows PowerShell 5.1 reads scripts without a byte order mark in the
ANSI code page): Turkish text is written with \uXXXX escapes and decoded at run time.
#>
param(
    [string]$Lang = '',
    [string]$Platform = '',
    [string]$Mode = '',
    [string]$Sources = '',
    [string]$Dir = '',
    [string]$Ref = '',
    [string]$ExpectCommit = $env:HEALTHOS_EXPECT_COMMIT,
    [switch]$VerifyTag,
    [string]$SignerKey = $env:HEALTHOS_SIGNER_KEY,
    [string]$GarminKeyFile = '',
    [string]$GoogleClientId = '',
    [string]$GoogleClientSecret = '',
    [string]$AppleReceiver = '',
    [string]$Backups = '',
    [string]$Autostart = '',
    [string]$Umay = '',
    [string]$ProfileSex = '',
    [string]$EnvOut = '',
    [switch]$NonInteractive,
    [switch]$DryRun,
    [switch]$NoStart,
    [switch]$AllowNonLoopbackPorts,
    [switch]$Help
)
# A stock Windows PC has the Restricted (or AllSigned) execution policy, which would block
# deploy\windows\common.ps1 and the scripts it uses. Bypass for this
# process only: no administrator rights, nothing is stored. (A policy set by Group Policy still
# wins; PowerShell 7 on macOS/Linux has no execution policy.)
try { Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass -Force -ErrorAction Stop } catch { $null = $_ }
# Uninitialized variables, missing properties and failing cmdlets stop the installer instead of
# going on with an empty value. Native commands keep their own exit codes: each one runs inside a
# narrow ErrorActionPreference = 'Continue' block (Windows PowerShell 5.1 turns redirected stderr
# into errors) that is restored in `finally`.
$HealthOSPreviousErrorAction = $ErrorActionPreference
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$HEALTHOS_INSTALLER_VERSION = "0.3.1.1"

$HealthOSRepoUrl = 'https://github.com/M3rgen/HealthOS.git'
$ReleaseSignerPublic = 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIKmKaWy+NMxAu8VHI8EqY6cKZnJ3Sbh+KcA6L1OO6Qrx'
$HealthOSRawUrl = 'https://raw.githubusercontent.com/M3rgen/HealthOS'
# Empty for `irm | iex` and a scriptblock (no file; their command has no Path property).
$HealthOSInstallerFile = ''
if ($MyInvocation.MyCommand.PSObject.Properties['Path']) { $HealthOSInstallerFile = $MyInvocation.MyCommand.Path }
$HealthOSExtraArgs = @($args)
$HealthOSPlatforms = @('linux', 'raspberrypi', 'nas', 'macos', 'windows', 'vps')
# COMPOSE_FILE entries the installer manages; every other entry is the user's and is kept.
# docker-compose.windows.yml and docker-compose.linux.example.yml are no longer in the repository:
# an older COMPOSE_FILE loses their entries.
$HealthOSManagedCompose = @('docker-compose.yml', 'docker-compose.dev.yml', 'docker-compose.garmin.yml',
    'docker-compose.apple.yml', 'docker-compose.windows.yml', 'docker-compose.linux.example.yml')

# ---------------------------------------------------------------------------------------------
# Output and questions

function M {
    # English or Turkish text; Turkish is stored with \uXXXX escapes (see the header).
    param([string]$En, [string]$Tr)
    if ($script:InstallLang -eq 'tr') { return [regex]::Unescape($Tr) }
    return $En
}

function Say {
    param([string]$Text, [string]$Color = '')
    if ($Color) { Write-Host $Text -ForegroundColor $Color } else { Write-Host $Text }
}

function Say-Step {
    param([string]$Text)
    Write-Host ''
    Write-Host ('== ' + $Text) -ForegroundColor Cyan
}

function Say-Warn {
    param([string]$Text)
    Write-Host ((M 'Warning: ' 'Uyar\u0131: ') + $Text) -ForegroundColor Yellow
}

function Say-Plan {
    # Dry run: every action that would change something is printed instead of done.
    param([string]$Text)
    Write-Host ('[dry-run] ' + $Text) -ForegroundColor DarkCyan
}

function Stop-Installer {
    param([int]$Code, [string]$Message)
    $exception = New-Object System.Exception($Message)
    $record = New-Object System.Management.Automation.ErrorRecord($exception, 'HealthOSInstallerExit',
        [System.Management.Automation.ErrorCategory]::NotSpecified, $Code)
    throw $record
}

function Read-Answer {
    param([string]$Question, [string]$Default)
    if ($script:Unattended) { return $Default }
    $suffix = ''
    if ($Default -ne '') { $suffix = " [$Default]" }
    $answer = Read-Host ($Question + $suffix)
    if ($null -eq $answer) { return $Default }
    $answer = $answer.Trim()
    if ($answer -eq '') { return $Default }
    return $answer
}

function Read-YesNo {
    param([string]$Question, [string]$Default)
    while ($true) {
        $hint = M 'yes/no' 'evet/hay\u0131r'
        $answer = Read-Answer "$Question ($hint)" (ConvertTo-YesNoLabel $Default)
        $value = ConvertFrom-YesNo $answer
        if ($value) { return $value }
        Say (M 'Please answer yes or no.' 'L\u00fctfen evet ya da hay\u0131r yaz\u0131n.') Yellow
    }
}

function ConvertTo-YesNoLabel {
    param([string]$Value)
    if ($script:InstallLang -eq 'tr') {
        if ($Value -eq 'yes') { return 'evet' }
        return [regex]::Unescape('hay\u0131r')
    }
    return $Value
}

function ConvertFrom-YesNo {
    param([string]$Value)
    $text = ([string]$Value).Trim().ToLowerInvariant()
    if (@('yes', 'y', 'true', '1', 'evet', 'e') -contains $text) { return 'yes' }
    if (@('no', 'n', 'false', '0', 'h', [regex]::Unescape('hay\u0131r'), 'hayir') -contains $text) { return 'no' }
    return ''
}

# ---------------------------------------------------------------------------------------------
# Help

function Show-Usage {
    $english = @'
HealthOS installer for Windows 10/11 (Docker Desktop, WSL 2 backend)

Usage: .\install.ps1 [options]
  irm https://raw.githubusercontent.com/M3rgen/HealthOS/v0.3.1.1/install.ps1 | iex

Options (the same as install.sh):
  -Lang en|tr                  language (asked; English preselected)
  -Platform linux|raspberrypi|nas|macos|windows|vps
                               target platform; this script installs `windows`, the others are
                               set up on that machine with install.sh (default: windows)
  -Mode full|trial             full (default): keeps your data, daily backups; Google only if
                               you choose it as a source
                               trial: only to look around and leave; do not keep data in it,
                               there are no backups
  -Sources google,garmin,apple data sources, comma separated, or `none` (default: none);
                               written to .env as HEALTHOS_SOURCES
  -Dir PATH                    checkout directory (default: this checkout, else %USERPROFILE%\healthos;
                               an existing %USERPROFILE%\healtos checkout is reused)
  -Ref REF                     git ref to clone when bootstrapping (default: the release tag
                               v<VERSION> of this installer; main only with -Ref main)
  -ExpectCommit ID             verify HEAD (40 hex digits; also HEALTHOS_EXPECT_COMMIT)
  -VerifyTag                   verify the release tag's SSH signature
  -SignerKey 'TYPE BASE64'    use this public key and verify the tag
                               (ssh-ed25519; HEALTHOS_SIGNER_KEY)
  -GarminKeyFile PATH          Garmin Connect Personal API key file
  -GoogleClientId ID           Google OAuth client ID
  -GoogleClientSecret S        Google OAuth client secret
  -AppleReceiver yes|no        Health Auto Export receiver (default: no)
  -Backups yes|no              daily encrypted backup at 03:30 (default: yes in full, no in trial)
  -Autostart yes|no            start Docker Desktop at sign-in (default: yes)
  -Umay yes|no                 Umay bridge as a sign-in task (default: no)
  -ProfileSex male|female|skip profile sex: only picks the body figure shown on the overview,
                               changeable later in the dashboard (default: skip, not set;
                               nothing is guessed); written to .env as HEALTHOS_PROFILE_SEX
  -NonInteractive              never ask; use the options and the defaults
  -DryRun                      print every action, write the .env it would write to -EnvOut
                               (default <dir>\.env.dry-run); no tasks, no clone
  -EnvOut PATH                 where -DryRun writes its .env
  -NoStart                     configure only, do not start the stack
  -AllowNonLoopbackPorts        warn about non-loopback ports and unsupported network settings
  -Help                        this help

Never deleted or overwritten: .env (copied first to %LOCALAPPDATA%\HealthOS\env-backups,
readable only by you), secrets, volumes, backups. Exit codes: 0 ok, 1 a step failed, 2 bad arguments or unsupported environment.
Compose port bindings are checked before start, and reported with -DryRun or -NoStart.
Linux server is the recommended platform for an always-on install.
'@
    $turkish = @'
Windows 10/11 i\u00e7in HealthOS kurulumu (Docker Desktop, WSL 2 altyap\u0131s\u0131)

Kullan\u0131m: .\\install.ps1 [se\u00e7enekler]
  irm https://raw.githubusercontent.com/M3rgen/HealthOS/v0.3.1.1/install.ps1 | iex

Se\u00e7enekler (install.sh ile ayn\u0131):
  -Lang en|tr                  dil (sorulur; \u0130ngilizce \u00f6nse\u00e7ili)
  -Platform linux|raspberrypi|nas|macos|windows|vps
                               hedef platform; bu betik `windows` kurar, di\u011ferleri o makinede
                               install.sh ile kurulur (varsay\u0131lan: windows)
  -Mode full|trial             full (varsay\u0131lan): verilerinizi saklar, g\u00fcnl\u00fck yedek; Google
                               yaln\u0131z kaynak olarak se\u00e7erseniz gerekir
                               trial: yaln\u0131z bak\u0131p \u00e7\u0131kmak i\u00e7in; veri saklamay\u0131n,
                               yedek yok
  -Sources google,garmin,apple veri kaynaklar\u0131, virg\u00fclle ya da `none` (varsay\u0131lan: none);
                               .env'e HEALTHOS_SOURCES olarak yaz\u0131l\u0131r
  -Dir YOL                     kurulum klas\u00f6r\u00fc (varsay\u0131lan: bu klon, yoksa %USERPROFILE%\\healthos;
                               var olan %USERPROFILE%\\healtos klonu kullan\u0131l\u0131r)
  -Ref REF                     klonlanacak git ref'i (varsay\u0131lan: bu kurulumun s\u00fcr\u00fcm
                               etiketi v<VERSION>; main yaln\u0131z -Ref main ile)
  -ExpectCommit ID             HEAD'i do\u011frula (40 onalt\u0131l\u0131k karakter; HEALTHOS_EXPECT_COMMIT de kullan\u0131labilir)
  -VerifyTag                   s\u00fcr\u00fcm etiketinin SSH imzas\u0131n\u0131 do\u011frula
  -SignerKey 'T\u00dcR BASE64'     bu a\u00e7\u0131k anahtarla etiketi do\u011frula
                               (ssh-ed25519; HEALTHOS_SIGNER_KEY)
  -GarminKeyFile YOL           Garmin Connect Personal API anahtar dosyas\u0131
  -GoogleClientId ID           Google OAuth istemci kimli\u011fi
  -GoogleClientSecret S        Google OAuth istemci s\u0131rr\u0131
  -AppleReceiver yes|no        Health Auto Export al\u0131c\u0131s\u0131 (varsay\u0131lan: no)
  -Backups yes|no              her g\u00fcn 03:30'da \u015fifreli yedek (varsay\u0131lan: full'da yes, trial'da no)
  -Autostart yes|no            oturum a\u00e7\u0131l\u0131nca Docker Desktop'u ba\u015flat (varsay\u0131lan: yes)
  -Umay yes|no                 Umay k\u00f6pr\u00fcs\u00fc oturum g\u00f6revi olarak (varsay\u0131lan: no)
  -ProfileSex male|female|skip profil cinsiyeti: yaln\u0131z genel bak\u0131\u015ftaki beden fig\u00fcr\u00fcn\u00fc se\u00e7er,
                               sonra panelden de\u011fi\u015fir (varsay\u0131lan: skip, belirtilmedi;
                               tahmin edilmez); .env'e HEALTHOS_PROFILE_SEX olarak yaz\u0131l\u0131r
  -NonInteractive              hi\u00e7 sorma; se\u00e7enekleri ve varsay\u0131lanlar\u0131 kullan
  -DryRun                      her ad\u0131m\u0131 yaz, yazaca\u011f\u0131 .env'i -EnvOut'a yaz
                               (varsay\u0131lan <klas\u00f6r>\\.env.dry-run); g\u00f6rev ve klon yok
  -EnvOut YOL                  -DryRun'\u0131n .env'i yazaca\u011f\u0131 yer
  -NoStart                     yaln\u0131z yap\u0131land\u0131r, y\u0131\u011f\u0131n\u0131 ba\u015flatma
  -AllowNonLoopbackPorts        d\u00f6ng\u00fc d\u0131\u015f\u0131 portlar\u0131 ve ana makine a\u011f\u0131n\u0131 engellemek yerine uyar
  -Help                        bu yard\u0131m

Asla silinmez ve \u00fczerine yaz\u0131lmaz: .env (\u00f6nce %LOCALAPPDATA%\\HealthOS\\env-backups i\u00e7ine
kopyalan\u0131r, yaln\u0131z siz okuyabilirsiniz), s\u0131rlar, birimler, yedekler. \u00c7\u0131k\u0131\u015f kodlar\u0131: 0 tamam, 1 bir ad\u0131m ba\u015far\u0131s\u0131z,
2 hatal\u0131 se\u00e7enek ya da desteklenmeyen ortam.
Compose port ba\u011flamalar\u0131 ba\u015flatmadan \u00f6nce denetlenir, -DryRun veya -NoStart ile raporlan\u0131r.
S\u00fcrekli a\u00e7\u0131k bir kurulum i\u00e7in \u00f6nerilen platform Linux sunucudur.
'@
    # Both languages unless -Lang picked one.
    $english = $english.Replace('<VERSION>', $HEALTHOS_INSTALLER_VERSION)
    $turkish = $turkish.Replace('<VERSION>', $HEALTHOS_INSTALLER_VERSION)
    $chosen = ([string]$Lang).ToLowerInvariant()
    if ($chosen -ne 'tr') { Write-Host $english }
    if ($chosen -ne 'en') {
        if ($chosen -ne 'tr') { Write-Host '' }
        Write-Host ([regex]::Unescape($turkish))
    }
}

# ---------------------------------------------------------------------------------------------
# Arguments

function Test-Arguments {
    if ($HealthOSExtraArgs.Count -gt 0) {
        Stop-Installer 2 ((M 'unknown option or argument: {0} (see -Help)' 'bilinmeyen se\u00e7enek ya da arg\u00fcman: {0} (-Help''e bak\u0131n)') -f ($HealthOSExtraArgs -join ' '))
    }
    if ($Lang -and @('en', 'tr') -notcontains $Lang.ToLowerInvariant()) {
        Stop-Installer 2 ((M '-Lang must be en or tr, not {0}' '-Lang en ya da tr olmal\u0131, {0} de\u011fil') -f $Lang)
    }
    if ($Platform -and $HealthOSPlatforms -notcontains $Platform.ToLowerInvariant()) {
        Stop-Installer 2 ((M '-Platform must be one of {0}' '-Platform \u015funlardan biri olmal\u0131: {0}') -f ($HealthOSPlatforms -join ', '))
    }
    if ($Mode -and @('trial', 'full') -notcontains $Mode.ToLowerInvariant()) {
        Stop-Installer 2 (M '-Mode must be trial or full' '-Mode trial ya da full olmal\u0131')
    }
    if ($Sources) { [void](ConvertTo-SourceList $Sources $true) }
    foreach ($pair in @(@('-AppleReceiver', $AppleReceiver), @('-Backups', $Backups),
            @('-Autostart', $Autostart), @('-Umay', $Umay))) {
        if ($pair[1] -and @('yes', 'no') -notcontains $pair[1].ToLowerInvariant()) {
            Stop-Installer 2 ((M '{0} must be yes or no' '{0} yes ya da no olmal\u0131') -f $pair[0])
        }
    }
    if ($ProfileSex -and @('male', 'female', 'skip') -notcontains $ProfileSex.ToLowerInvariant()) {
        Stop-Installer 2 (M '-ProfileSex must be male, female or skip' '-ProfileSex male, female ya da skip olmal\u0131')
    }
    if ($EnvOut -and -not $DryRun) {
        Stop-Installer 2 (M '-EnvOut only works with -DryRun' '-EnvOut yaln\u0131z -DryRun ile \u00e7al\u0131\u015f\u0131r')
    }
    if (($script:BoundParameters.ContainsKey('ExpectCommit') -or $null -ne $env:HEALTHOS_EXPECT_COMMIT) -and
            $ExpectCommit -cnotmatch '\A[0-9a-fA-F]{40}\z') {
        Stop-Installer 2 (M '-ExpectCommit / HEALTHOS_EXPECT_COMMIT requires 40 hexadecimal characters.' '-ExpectCommit / HEALTHOS_EXPECT_COMMIT i\u00e7in 40 onalt\u0131l\u0131k karakter gerekir.')
    }
    $script:CheckReleaseTag = [bool]$VerifyTag
    $script:SignerPublic = $ReleaseSignerPublic
    if ($script:BoundParameters.ContainsKey('SignerKey') -or $null -ne $env:HEALTHOS_SIGNER_KEY) {
        if ($SignerKey -cnotmatch '\Assh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI[A-P][A-Za-z0-9+/]{42}\z') {
            Stop-Installer 2 (M '-SignerKey / HEALTHOS_SIGNER_KEY requires one ssh-ed25519 public key without a comment.' '-SignerKey / HEALTHOS_SIGNER_KEY i\u00e7in yorum alan\u0131 olmayan tek bir ssh-ed25519 a\u00e7\u0131k anahtar\u0131 gerekir.')
        }
        $script:SignerPublic = $SignerKey
        $script:CheckReleaseTag = $true
    }
    # An explicit flag is honoured or fails (without -GarminKeyFile a missing default key file
    # only leaves Garmin off).
    if ($GarminKeyFile -and -not (Test-Path -LiteralPath (Resolve-UserPath $GarminKeyFile) -PathType Leaf)) {
        Stop-Installer 2 ((M '-GarminKeyFile {0} does not exist. Save your Garmin Personal API key in that file (one line) and run the installer again, or leave -GarminKeyFile out.' '-GarminKeyFile {0} yok. Garmin Personal API anahtar\u0131n\u0131z\u0131 bu dosyaya (tek sat\u0131r) kaydedip kurulumu yeniden \u00e7al\u0131\u015ft\u0131r\u0131n ya da -GarminKeyFile vermeyin.') -f (Resolve-UserPath $GarminKeyFile))
    }
}

function ConvertTo-SourceList {
    # 'google,garmin' or '1,3' -> @('google','garmin'); 'none' -> @(). $Strict: exit 2 on errors.
    param([string]$Text, [bool]$Strict)
    $names = @{ '1' = 'google'; '2' = 'garmin'; '3' = 'apple'; '4' = 'none'; '0' = 'none' }
    $result = @()
    $sawNone = $false
    foreach ($part in ($Text -split '[,\s]+')) {
        $item = $part.Trim().ToLowerInvariant()
        if ($item -eq '') { continue }
        if ($names.ContainsKey($item)) { $item = $names[$item] }
        if (@('google', 'garmin', 'apple') -contains $item) {
            if ($result -notcontains $item) { $result += $item }
        } elseif ($item -eq 'none') {
            $sawNone = $true
        } else {
            if ($Strict) {
                Stop-Installer 2 ((M '-Sources: unknown source {0} (google, garmin, apple or none)' '-Sources: bilinmeyen kaynak {0} (google, garmin, apple ya da none)') -f $part)
            }
            return $null
        }
    }
    if ($sawNone -and $result.Count -gt 0) {
        if ($Strict) {
            Stop-Installer 2 (M '-Sources: none cannot be combined with other sources' '-Sources: none ba\u015fka kaynakla birlikte kullan\u0131lamaz')
        }
        return $null
    }
    return , $result
}

# ---------------------------------------------------------------------------------------------
# Host facts

function Test-IsWindowsHost {
    return [System.Environment]::OSVersion.Platform -eq [System.PlatformID]::Win32NT
}

function Get-HostLabel {
    if (Test-IsWindowsHost) { return 'Windows' }
    # $IsMacOS does not exist in Windows PowerShell 5.1 (StrictMode would stop on it).
    if (Get-Variable -Name IsMacOS -ValueOnly -ErrorAction SilentlyContinue) { return 'macOS' }
    return 'Linux'
}

function Test-Checkout {
    param([string]$Path)
    if (-not $Path) { return $false }
    # Same test as install.sh.
    $required = @((Join-Path $Path 'docker-compose.yml'), (Join-Path $Path '.env.example'),
        (Join-Path (Join-Path $Path 'scripts') 'backup.sh'))
    foreach ($candidate in $required) {
        if (-not (Test-Path -LiteralPath $candidate -PathType Leaf)) { return $false }
    }
    return $true
}

function Test-CheckoutCandidate {
    param([string]$Path)
    if (Test-Checkout $Path) { return $true }
    if (-not $Path -or (-not $script:CheckReleaseTag -and -not $ExpectCommit)) { return $false }
    if (-not (Test-Path -LiteralPath (Join-Path $Path '.git'))) { return $false }
    $git = Find-Tool 'git'
    if (-not $git) { return $false }
    # A deleted checkout marker must reach worktree verification too.
    $result = Invoke-ReleaseGit $git @('-C', $Path, '--git-dir=.git', '--no-replace-objects',
        'ls-tree', '-r', '--name-only', 'HEAD', '--', '.env.example', 'docker-compose.yml', 'scripts/backup.sh')
    return ($result.Code -eq 0 -and ($result.Lines -join "`n") -ceq ".env.example`ndocker-compose.yml`nscripts/backup.sh")
}

function Get-DefaultDir {
    $base = $HOME
    if ((Test-IsWindowsHost) -and $env:USERPROFILE) { $base = $env:USERPROFILE }
    $path = Join-Path $base 'healthos'
    # Up to 0.2.2 the default was the misspelled 'healtos': an existing checkout there stays
    # where it is (nothing is moved) while the new default holds none.
    $legacy = Join-Path $base 'healtos'
    if (-not (Test-CheckoutCandidate $path) -and (Test-CheckoutCandidate $legacy)) {
        Say ((M 'Using the existing checkout {0} (the default before the rename to HealthOS); nothing is moved.' 'Var olan {0} klonu kullan\u0131l\u0131yor (HealthOS ad\u0131ndan \u00f6nceki varsay\u0131lan); hi\u00e7bir \u015fey ta\u015f\u0131nmaz.') -f $legacy)
        return $legacy
    }
    return $path
}

function Find-Tool {
    param([string]$Name)
    $command = Get-Command -Name $Name -CommandType Application -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($null -eq $command) { return $null }
    return $command.Path
}

# ---------------------------------------------------------------------------------------------
# Bootstrap: clone when not run from a checkout

function Resolve-Checkout {
    $scriptDir = ''
    if ($HealthOSInstallerFile) { $scriptDir = Split-Path -Parent $HealthOSInstallerFile }
    if ($Dir) {
        $target = [System.IO.Path]::GetFullPath($ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Dir))
    } elseif (Test-CheckoutCandidate $scriptDir) {
        $target = $scriptDir
    } elseif (Test-CheckoutCandidate (Get-Location).ProviderPath) {
        $target = (Get-Location).ProviderPath
    } else {
        $target = Get-DefaultDir
        $target = Read-Answer (M 'Install directory (HealthOS will be cloned here)' 'Kurulum dizini (HealthOS buraya klonlan\u0131r)') $target
        $target = [System.IO.Path]::GetFullPath($ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($target))
    }
    $existing = Test-CheckoutCandidate $target
    $script:UnverifiedSource = if ($existing) { Test-UnverifiedSource $target } else { Test-UnverifiedSource }
    if ($script:UnverifiedSource) {
        Say-Step (M 'Source plan' 'Kaynak plan\u0131')
        Show-UnverifiedSource
    }
    if ($existing) { return $target }
    return (Invoke-Bootstrap $target)
}

function Invoke-Bootstrap {
    param([string]$Target)
    # The release tag of this installer, so the clone matches the script that was reviewed;
    # main only when asked for with -Ref main.
    $ref = $Ref
    if (-not $ref) { $ref = Get-DefaultRef }
    Say-Step (M 'Getting HealthOS' 'HealthOS indiriliyor')
    if ((Test-Path -LiteralPath $Target) -and @(Get-ChildItem -LiteralPath $Target -Force).Count -gt 0) {
        Stop-Installer 2 ((M '{0} exists, is not empty and is not a HealthOS checkout; nothing was changed. Choose another -Dir.' '{0} var, bo\u015f de\u011fil ve bir HealthOS klonu de\u011fil; hi\u00e7bir \u015fey de\u011fi\u015ftirilmedi. Ba\u015fka bir -Dir se\u00e7in.') -f $Target)
    }
    if ($script:CheckReleaseTag) {
        Install-VerifiedRelease $Target -Cloned
        if ($DryRun) { Stop-Installer 0 '' }
        return (Complete-Bootstrap $Target $ref)
    }
    $git = Find-Tool 'git'
    if ($DryRun) {
        if (-not $git) { Say-Warn (M 'git was not found; install it with: winget install -e --id Git.Git' 'git bulunamad\u0131; \u015funu kurun: winget install -e --id Git.Git') }
        Say-Plan "git clone --branch $ref $HealthOSRepoUrl `"$Target`""
        Show-CheckoutCommitPlan
        Say (M 'Dry run: nothing was cloned. Run the installer inside a checkout with -DryRun to preview the .env as well.' 'Deneme \u00e7al\u0131\u015fmas\u0131: hi\u00e7bir \u015fey klonlanmad\u0131. .env \u00f6nizlemesi i\u00e7in kurulumu bir klonun i\u00e7inde -DryRun ile \u00e7al\u0131\u015ft\u0131r\u0131n.')
        Stop-Installer 0 ''
    }
    if (-not $git) {
        Stop-Installer 2 (M 'git is required to download HealthOS. Install it with: winget install -e --id Git.Git (or https://git-scm.com/download/win), open a new PowerShell window and run the installer again.' 'HealthOS''u indirmek i\u00e7in git gerekli. \u015eununla kurun: winget install -e --id Git.Git (ya da https://git-scm.com/download/win), yeni bir PowerShell penceresi a\u00e7\u0131p kurulumu yeniden \u00e7al\u0131\u015ft\u0131r\u0131n.')
    }
    Say ((M 'Cloning {0} ({1}) into {2}' '{0} ({1}) {2} klas\u00f6r\u00fcne klonlan\u0131yor') -f $HealthOSRepoUrl, $ref, $Target)
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try { & $git clone --branch $ref $HealthOSRepoUrl $Target | Out-Host } finally { $ErrorActionPreference = $previous }
    if ($LASTEXITCODE -ne 0) { Stop-Installer 1 (M 'git clone failed.' 'git clone ba\u015far\u0131s\u0131z oldu.') }
    Confirm-CheckoutCommit $Target -Cloned
    Confirm-CheckoutWorktree $Target
    return (Complete-Bootstrap $Target $ref)
}

function Complete-Bootstrap {
    param([string]$Target, [string]$Ref)
    $cloned = Join-Path $Target 'install.ps1'
    if (-not (Test-Path -LiteralPath $cloned -PathType Leaf)) {
        Stop-Installer 1 ((M 'The clone at {0} has no install.ps1 (ref {1} is too old).' '{0} klonunda install.ps1 yok ({1} ref''i \u00e7ok eski).') -f $Target, $Ref)
    }
    $script:CheckoutCloned = $true
    return $Target
}

function Get-DefaultRef {
    return "v$HEALTHOS_INSTALLER_VERSION"
}

function Test-UnverifiedSource {
    param([string]$ExistingCheckout)
    if ($script:CheckReleaseTag -or $ExpectCommit) { return $false }
    if (-not $ExistingCheckout) { return ($Ref -and $Ref -cne (Get-DefaultRef)) }
    $git = Find-Tool 'git'
    if (-not $git) { return $true }
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $origin = [string](& $git -C $ExistingCheckout --git-dir=.git remote get-url origin 2>$null)
        return ($LASTEXITCODE -ne 0 -or $origin -cne $HealthOSRepoUrl)
    } finally { $ErrorActionPreference = $previous }
}

function Show-UnverifiedSource {
    Say-Warn (M 'Content was not verified. Use -ExpectCommit with the trusted full commit ID.' '\u0130\u00e7erik do\u011frulanmad\u0131. G\u00fcvenilir tam commit kimli\u011fini -ExpectCommit ile verin.')
}

function Show-CheckoutCommitPlan {
    if ($ExpectCommit) {
        Say-Plan ((M 'would verify HEAD against commit {0}.' 'HEAD, {0} commit kimli\u011fiyle kar\u015f\u0131la\u015ft\u0131r\u0131l\u0131rd\u0131.') -f $ExpectCommit)
    }
}

function Confirm-CheckoutCommit {
    param([string]$Target, [switch]$Cloned)
    if (-not $ExpectCommit) { return }
    $git = Find-Tool 'git'
    if (-not $git) { Stop-Installer 2 (M 'git is required to verify HEAD.' 'HEAD''i do\u011frulamak i\u00e7in git gerekir.') }
    $repo = $HealthOSRepoUrl
    $ref = $Ref
    if (-not $ref) { $ref = Get-DefaultRef }
    $previous = $ErrorActionPreference
    if (-not $Cloned) {
        $ErrorActionPreference = 'Continue'
        try {
            $repo = [string](& $git -C $Target --git-dir=.git remote get-url origin 2>$null)
            if ($LASTEXITCODE -ne 0 -or -not $repo) { $repo = $Target }
            $ref = [string](& $git -C $Target --git-dir=.git symbolic-ref -q --short HEAD 2>$null)
            if ($LASTEXITCODE -ne 0 -or -not $ref) { $ref = 'HEAD' }
        } finally {
            $ErrorActionPreference = $previous
        }
    }
    # Resolve .git at the target so a missing repository cannot fall back to a parent.
    $ErrorActionPreference = 'Continue'
    try { $found = [string](& $git -C $Target --git-dir=.git rev-parse --verify 'HEAD^{commit}') } finally { $ErrorActionPreference = $previous }
    if ($LASTEXITCODE -ne 0 -or -not $found) { $found = M 'unavailable' 'belirlenemedi' }
    if ($found -ne $ExpectCommit) {
        Stop-Installer 1 ((M 'Commit verification failed: expected {0}, found {1}; repository {2}, ref {3}.' 'Commit do\u011frulamas\u0131 ba\u015far\u0131s\u0131z: beklenen {0}, bulunan {1}; depo {2}, ref {3}.') -f $ExpectCommit, $found, $repo, $ref)
    }
}

function Stop-CheckoutIntegrity {
    param([string]$Detail)
    Stop-Installer 1 ((M 'Worktree verification failed. {0} Use a clean clone or run without source verification flags.' '\u00c7al\u0131\u015fma a\u011fac\u0131 do\u011frulamas\u0131 ba\u015far\u0131s\u0131z. {0} Temiz bir klon kullan\u0131n ya da kaynak do\u011frulama bayraklar\u0131 olmadan \u00e7al\u0131\u015ft\u0131r\u0131n.') -f $Detail)
}

function Confirm-CheckoutWorktree {
    param([string]$Target)
    if (-not $script:CheckReleaseTag -and -not $ExpectCommit) { return }
    $git = Find-Tool 'git'
    $options = @('-C', $Target, '--git-dir=.git', '--work-tree=.', '--no-optional-locks', '--no-replace-objects',
        '-c', 'core.fsmonitor=false', '-c', 'core.ignoreStat=false', '-c', 'core.quotePath=true', '-c', 'diff.autorefreshindex=true')
    $diffOptions = @('--name-only', '--no-renames', '--no-ext-diff', '--no-textconv', '--no-relative', '--ignore-submodules=dirty')
    $previousIndex = $env:GIT_INDEX_FILE
    $previousConfig = $env:GIT_CONFIG
    try {
        # Use this checkout's index and keep Git's built-in text normalization.
        $env:GIT_INDEX_FILE = $null
        $env:GIT_CONFIG = $null
        $filters = Invoke-ReleaseGit $git ($options + @('config', '--name-only', '--get-regexp', '^filter\..*\.(clean|process)$')) -StdoutOnly
        if ($filters.Code -notin @(0, 1)) {
            Stop-CheckoutIntegrity (M 'Could not read Git filter settings.' 'Git filtre ayarlar\u0131 okunamad\u0131.')
        }
        foreach ($setting in $filters.Lines) {
            # Do not execute an external clean filter while inspecting the worktree.
            $options += @('-c', "$setting=", '-c', (($setting -creplace '\.[^.]+$') + '.required=false'))
        }
        # Check each side of the index, using Git's content comparison after stat changes.
        $diffArgs = $options + @('diff') + $diffOptions
        $staged = Invoke-ReleaseGit $git ($diffArgs + @('--cached', 'HEAD', '--')) -StdoutOnly
        $unstaged = Invoke-ReleaseGit $git ($diffArgs + @('--')) -StdoutOnly
        $entries = Invoke-ReleaseGit $git ($options + @('ls-files', '-v')) -StdoutOnly
        if ($staged.Code -ne 0 -or $unstaged.Code -ne 0 -or $entries.Code -ne 0) {
            Stop-CheckoutIntegrity (M 'Could not inspect tracked paths.' '\u0130zlenen yollar denetlenemedi.')
        }
    } finally {
        $env:GIT_INDEX_FILE = $previousIndex
        $env:GIT_CONFIG = $previousConfig
    }
    $seen = [Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
    $paths = @(
        $staged.Lines
        $unstaged.Lines
        foreach ($line in $entries.Lines) { if ($line -cmatch '^[a-zS] ') { $line.Substring(2) } }
    )
    foreach ($path in $paths) {
        if ($seen.Add($path) -and $seen.Count -le 10) { [Console]::Error.WriteLine("  $path") }
    }
    if (-not $seen.Count) { return }
    if ($seen.Count -gt 10) {
        [Console]::Error.WriteLine(('  ' + (M 'and {0} more' 've {0} tane daha')) -f ($seen.Count - 10))
    }
    Stop-CheckoutIntegrity (M 'Tracked paths are changed or marked assume-unchanged or skip-worktree.' '\u0130zlenen yollar de\u011fi\u015fmi\u015f ya da assume-unchanged veya skip-worktree i\u015faretli.')
}

function Invoke-ReleaseGit {
    param([string]$Git, [string[]]$GitArgs, [string]$IsolatedConfig, [switch]$StdoutOnly)
    $PSNativeCommandUseErrorActionPreference = $false
    $previousGlobal = $env:GIT_CONFIG_GLOBAL
    $previousNoSystem = $env:GIT_CONFIG_NOSYSTEM
    try {
        if ($IsolatedConfig) {
            $env:GIT_CONFIG_GLOBAL = $IsolatedConfig
            $env:GIT_CONFIG_NOSYSTEM = '1'
        }
        $previous = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try {
            $output = @(
                if ($StdoutOnly) { & $Git @GitArgs 2>$null } else { & $Git @GitArgs 2>&1 }
            )
            $code = $LASTEXITCODE
        } finally { $ErrorActionPreference = $previous }
        return @{ Code = $code; Lines = @($output | ForEach-Object { $_.ToString() }) }
    } finally {
        if ($IsolatedConfig) {
            $env:GIT_CONFIG_GLOBAL = $previousGlobal
            $env:GIT_CONFIG_NOSYSTEM = $previousNoSystem
        }
    }
}

function Stop-ReleaseVerification {
    param([hashtable]$Release, [string]$Detail)
    Stop-Installer 1 ((M 'Tag verification failed: ref {0}, repository {1}, expected {2}; found: {3}' 'Etiket do\u011frulamas\u0131 ba\u015far\u0131s\u0131z: ref {0}, depo {1}, beklenen {2}; bulunan: {3}') -f $Release.Ref, $Release.Repo, $Release.Fingerprint, $Detail)
}

function Find-ReleaseSshKeygen {
    param([string]$Git)
    if (Test-IsWindowsHost) {
        # Git for Windows puts usr/bin alongside mingw64 (which contains the Git exec path).
        $execPath = Invoke-ReleaseGit $Git @('--exec-path')
        if ($execPath.Code -eq 0 -and $execPath.Lines.Count -eq 1) {
            $bundled = [IO.Path]::GetFullPath((Join-Path $execPath.Lines[0] '../../../usr/bin/ssh-keygen.exe'))
            if (Test-Path -LiteralPath $bundled -PathType Leaf) { return $bundled }
        }
    }
    return (Find-Tool 'ssh-keygen')
}

function Get-ReleaseVerification {
    param([string]$Target, [switch]$Cloned)
    $ref = $Ref
    if (-not $ref) { $ref = Get-DefaultRef }
    $sha256 = [Security.Cryptography.SHA256]::Create()
    try {
        $blob = [Convert]::FromBase64String($script:SignerPublic.Substring('ssh-ed25519 '.Length))
        $fingerprint = 'SHA256:' + [Convert]::ToBase64String($sha256.ComputeHash($blob)).TrimEnd('=')
    } finally {
        $sha256.Dispose()
    }
    $git = Find-Tool 'git'
    $repo = $HealthOSRepoUrl
    if (-not $Cloned) {
        $repo = $Target
        if ($git) {
            $origin = Invoke-ReleaseGit $git @('-C', $Target, '--git-dir=.git', 'remote', 'get-url', 'origin')
            if ($origin.Code -eq 0 -and $origin.Lines.Count -eq 1) { $repo = $origin.Lines[0] }
        }
    }
    $release = @{ Ref = $ref; Repo = $repo; Fingerprint = $fingerprint; Git = $git; Keygen = $null }
    if ($ref -cmatch '\A(?:main\z|HEAD\z|refs/heads/|-)') {
        Stop-ReleaseVerification $release (M 'a release tag is required' 'bir s\u00fcr\u00fcm etiketi gerekir')
    }
    if ($DryRun -and $Cloned) { return $release }
    if (-not $git) { Stop-ReleaseVerification $release (M 'Git missing (Git 2.34 or newer required)' 'Git bulunamad\u0131 (Git 2.34 veya yenisi gerekir)') }
    $version = Invoke-ReleaseGit $git @('--version')
    if ($version.Code -ne 0 -or ($version.Lines -join '') -notmatch '^git version (\d+)\.(\d+)' -or
        [version]::new([int]$Matches[1], [int]$Matches[2]) -lt [version]'2.34') {
        Stop-ReleaseVerification $release ((M '{0} (Git 2.34 or newer required)' '{0} (Git 2.34 veya yenisi gerekir)') -f ($version.Lines -join ' '))
    }
    $release.Keygen = Find-ReleaseSshKeygen $git
    if (-not $release.Keygen) {
        Stop-ReleaseVerification $release (M 'ssh-keygen missing (OpenSSH 8.8 or newer recommended)' 'ssh-keygen bulunamad\u0131 (OpenSSH 8.8 veya yenisi \u00f6nerilir)')
    }
    if ((Invoke-ReleaseGit $git @('check-ref-format', "refs/tags/$ref")).Code -ne 0) {
        Stop-ReleaseVerification $release (M 'invalid tag name' 'ge\u00e7ersiz etiket ad\u0131')
    }
    return $release
}

function New-ReleaseScratch {
    param([string]$Parent)
    if (-not (Test-IsWindowsHost)) {
        $scratch = & (Find-Tool 'mktemp') -d (Join-Path $Parent '.healthos-tag.XXXXXXXX')
        if ($LASTEXITCODE -ne 0) { return $null }
        return [IO.DirectoryInfo]::new($scratch)
    }
    $path = Join-Path $Parent ('.healthos-tag.' + [Guid]::NewGuid().ToString('N'))
    $acl = [Security.AccessControl.DirectorySecurity]::new()
    $acl.SetAccessRuleProtection($true, $false)
    $user = [Security.Principal.WindowsIdentity]::GetCurrent().User
    $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
        $user, 'FullControl', 'ContainerInherit, ObjectInherit', 'None', 'Allow'))
    if ($PSVersionTable.PSVersion.Major -lt 6) {
        return [IO.Directory]::CreateDirectory($path, $acl)
    }
    $directory = [IO.DirectoryInfo]::new($path)
    [IO.FileSystemAclExtensions]::CreateDirectory($directory, $acl)
    return $directory
}

function Confirm-ReleaseTag {
    param([hashtable]$Release, [string]$Target, [string]$Scratch)
    $git = $Release.Git
    $tagRef = "refs/tags/$($Release.Ref)"
    $options = @('-C', $Target, '--git-dir=.git', '--no-replace-objects')
    $object = Invoke-ReleaseGit $git ($options + @('show-ref', '--verify', '--hash', $tagRef))
    if ($object.Code -ne 0) { Stop-ReleaseVerification $Release (M 'tag ref absent' 'etiket ref''i yok') }
    $oid = $object.Lines[0]
    $type = Invoke-ReleaseGit $git ($options + @('cat-file', '-t', $oid))
    if ($type.Code -ne 0 -or $type.Lines[0] -cne 'tag') {
        Stop-ReleaseVerification $Release (M 'lightweight tag (annotated tag required)' 'hafif etiket (a\u00e7\u0131klamal\u0131 etiket gerekir)')
    }
    # Match the signed name as well as the ref. The signed object must directly name a commit.
    $tag = Invoke-ReleaseGit $git ($options + @('cat-file', 'tag', $oid))
    if ($tag.Code -ne 0 -or $tag.Lines.Count -lt 3 -or $tag.Lines[0] -cnotmatch '^object ([0-9a-f]+)$' -or
        $tag.Lines[1] -cne 'type commit' -or $tag.Lines[2] -cne "tag $($Release.Ref)") {
        Stop-ReleaseVerification $Release (M 'signed tag name or target does not match' 'etiketin imzal\u0131 ad\u0131 veya hedefi uyu\u015fmuyor')
    }
    $tagCommit = $Matches[1]
    $scratchPath = $Scratch.Replace('\', '/')
    [IO.File]::WriteAllText("$scratchPath/allowed-signers", "healthos-release namespaces=`"git`" $script:SignerPublic`n")
    [IO.File]::WriteAllText("$scratchPath/revocations", '')
    [IO.File]::WriteAllText("$scratchPath/gitconfig", '')
    # Git dispatches verification by signature format. Only the SSH backend may run.
    $signature = Invoke-ReleaseGit $git ($options + @('-c', 'gpg.format=ssh', '-c', 'gpg.minTrustLevel=fully',
        '-c', "gpg.ssh.program=$($Release.Keygen.Replace('\', '/'))", '-c', "gpg.ssh.allowedSignersFile=$scratchPath/allowed-signers",
        '-c', "gpg.ssh.revocationFile=$scratchPath/revocations", '-c', "gpg.openpgp.program=$scratchPath/disabled",
        '-c', "gpg.x509.program=$scratchPath/disabled", 'verify-tag', '--', $oid)) -IsolatedConfig "$scratchPath/gitconfig"
    if ($signature.Code -ne 0) {
        Stop-ReleaseVerification $Release ((M '{0} (requires OpenSSH ssh-keygen with SSH signature support)' '{0} (SSH imza destekli OpenSSH ssh-keygen gerekir)') -f ($signature.Lines -join ' '))
    }
    $head = Invoke-ReleaseGit $git ($options + @('rev-parse', '--verify', 'HEAD^{commit}'))
    $found = $head.Lines -join ' '
    if ($head.Code -ne 0 -or $found -cne $tagCommit) {
        Stop-ReleaseVerification $Release ((M 'HEAD {0} differs from tag commit {1}' 'HEAD {0} ile etiket commit''i {1} farkl\u0131') -f $found, $tagCommit)
    }
}

function Install-VerifiedRelease {
    param([string]$Target, [switch]$Cloned)
    $release = Get-ReleaseVerification $Target -Cloned:$Cloned
    if ($DryRun -and $Cloned) {
        Say-Plan "git clone --no-checkout --branch $($release.Ref) $($release.Repo) `"$Target`""
        Say-Plan ((M 'would verify tag {0} with {1}.' '{0} etiketi {1} ile do\u011frulan\u0131rd\u0131.') -f $release.Ref, $release.Fingerprint)
        Show-CheckoutCommitPlan
        return
    }
    $parent = [IO.Path]::GetTempPath()
    if ($Cloned) {
        $remote = Invoke-ReleaseGit $release.Git @('ls-remote', '--exit-code', '--refs', '--', $release.Repo, "refs/tags/$($release.Ref)")
        if ($remote.Code -ne 0) {
            Stop-ReleaseVerification $release (M 'release tag absent or repository unavailable' 's\u00fcr\u00fcm etiketi yok veya depoya eri\u015filemiyor')
        }
        $parent = $Target
        while (-not [IO.Directory]::Exists($parent)) { $parent = Split-Path -Parent $parent }
    }
    $scratchDirectory = New-ReleaseScratch $parent
    if (-not $scratchDirectory) {
        Stop-ReleaseVerification $release (M 'cannot create private temporary directory' '\u00f6zel ge\u00e7ici dizin olu\u015fturulamad\u0131')
    }
    $scratch = $scratchDirectory.FullName
    try {
        $checkout = $Target
        if ($Cloned) {
            $checkout = Join-Path $scratch 'checkout'
            $clone = Invoke-ReleaseGit $release.Git @('clone', '--no-local', '--no-checkout', '--template=',
                '--branch', $release.Ref, '--', $release.Repo, $checkout)
            if ($clone.Code -ne 0) {
                Stop-ReleaseVerification $release ((M 'clone failed: {0}' 'klonlama ba\u015far\u0131s\u0131z: {0}') -f ($clone.Lines -join ' '))
            }
        }
        Confirm-ReleaseTag $release $checkout $scratch
        Confirm-CheckoutCommit $checkout -Cloned:$Cloned
        if ($Cloned) {
            [void][IO.Directory]::CreateDirectory($Target)
            [IO.Directory]::Move((Join-Path $checkout '.git'), (Join-Path $Target '.git'))
            $result = Invoke-ReleaseGit $release.Git @('-C', $Target, '--git-dir=.git', '--no-replace-objects',
                "--work-tree=$Target", '-c', "core.hooksPath=$scratch", 'checkout', '--detach', '--quiet', 'HEAD')
            if ($result.Code -ne 0) {
                Stop-ReleaseVerification $release ((M 'cannot check out the verified commit: {0}' 'do\u011frulanan commit a\u00e7\u0131lamad\u0131: {0}') -f ($result.Lines -join ' '))
            }
        }
        Confirm-CheckoutWorktree $Target
    } finally {
        # Git for Windows can make object files read-only. Only this private scratch tree is removed.
        if (Test-IsWindowsHost) {
            Get-ChildItem -LiteralPath $scratch -Recurse -Force -File | ForEach-Object {
                if ($_.IsReadOnly) { $_.IsReadOnly = $false }
            }
        }
        $scratchDirectory.Delete($true)
    }
}

function Get-InstallShUrl {
    # The install.sh of the same release.
    return "$HealthOSRawUrl/$(Get-DefaultRef)/install.sh"
}

# ---------------------------------------------------------------------------------------------
# Wizard

function Read-Menu {
    # Numbered menu; returns the chosen number (1-based). $Items holds English/Turkish pairs.
    param([string]$TitleEn, [string]$TitleTr, [int]$Default, [string[]]$Items)
    $count = $Items.Count / 2
    if ($script:Unattended) { return $Default }
    Write-Host ''
    Write-Host (M $TitleEn $TitleTr) -ForegroundColor Cyan
    for ($i = 0; $i -lt $count; $i++) {
        # Items may hold \uXXXX escapes in both languages (the Turkish option is always shown).
        Write-Host ('  {0}) {1}' -f ($i + 1), [regex]::Unescape((M $Items[2 * $i] $Items[2 * $i + 1])))
    }
    while ($true) {
        $answer = Read-Answer (M 'Choose' 'Se\u00e7in') ([string]$Default)
        $index = 0
        if ([int]::TryParse($answer, [ref]$index) -and $index -ge 1 -and $index -le $count) { return $index }
        Say ((M 'Please type a number from 1 to {0}.' 'L\u00fctfen 1 ile {0} aras\u0131nda bir say\u0131 yaz\u0131n.') -f $count) Yellow
    }
}

function Read-Secret {
    # Hidden input; empty when unattended.
    param([string]$Question)
    if ($script:Unattended) { return '' }
    $secure = Read-Host -Prompt $Question -AsSecureString
    if ($null -eq $secure -or $secure.Length -eq 0) { return '' }
    $pointer = [System.Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
    try {
        return [System.Runtime.InteropServices.Marshal]::PtrToStringBSTR($pointer).Trim()
    } finally {
        [System.Runtime.InteropServices.Marshal]::ZeroFreeBSTR($pointer)
    }
}

function Add-Note {
    param([string]$Text)
    $script:Notes.Add($Text)
}

function Get-CheckoutVersion {
    # The [project] version in the checkout's pyproject.toml; empty when it cannot be read.
    param([string]$Dir)
    $path = Join-Path $Dir 'pyproject.toml'
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { return '' }
    try { $lines = [System.IO.File]::ReadAllLines($path) } catch { return '' }
    $inProject = $false
    foreach ($line in $lines) {
        if ($line -match '^\[') { $inProject = ($line -match '^\[project\]\s*$'); continue }
        if ($inProject -and $line -match '^version\s*=\s*"([^"]*)"') { return $Matches[1] }
    }
    return ''
}

function Test-VersionOlder {
    # True when version A is an older release than B (numeric parts, X.Y.Z[.N]).
    param([string]$A, [string]$B)
    $x = @($A.Split('.') | ForEach-Object { [int]$_ })
    $y = @($B.Split('.') | ForEach-Object { [int]$_ })
    $count = [Math]::Max($x.Count, $y.Count)
    for ($i = 0; $i -lt $count; $i++) {
        $left = 0; $right = 0
        if ($i -lt $x.Count) { $left = $x[$i] }
        if ($i -lt $y.Count) { $right = $y[$i] }
        if ($left -lt $right) { return $true }
        if ($left -gt $right) { return $false }
    }
    return $false
}

function Get-CheckoutVersionNotice {
    # An existing checkout is built as it is: running another release's installer changes no code.
    param([string]$Found, [string]$Installer, [string]$Dir)
    if ($Found -notmatch '^[0-9]{1,9}(\.[0-9]{1,9})*$' -or $Found -eq $Installer) { return '' }
    if (Test-VersionOlder $Found $Installer) {
        return ((M 'This checkout holds HealthOS {0}; this installer is {1}. It builds and starts the checked-out {0} and does not change your code. To move to {1}: take a backup, read its release notes (some releases need extra steps), then in {2} run git fetch --tags; git checkout v{1} and run .\install.ps1 from there.' 'Bu kopyada HealthOS {0} var; bu kurulum arac\u0131 {1}. Kopyadaki {0} derlenip ba\u015flat\u0131l\u0131r, kodunuz de\u011fi\u015ftirilmez. {1} s\u00fcr\u00fcm\u00fcne ge\u00e7mek i\u00e7in: yedek al\u0131n, s\u00fcr\u00fcm notlar\u0131n\u0131 okuyun (baz\u0131 s\u00fcr\u00fcmler ek ad\u0131m ister), sonra {2} i\u00e7inde git fetch --tags; git checkout v{1} \u00e7al\u0131\u015ft\u0131r\u0131p .\\install.ps1''i oradan \u00e7al\u0131\u015ft\u0131r\u0131n.') -f $Found, $Installer, $Dir)
    }
    return ((M 'This checkout holds HealthOS {0}, newer than this installer ({1}). It builds and starts {0}. Do not check out an older release over a newer database; use the installer in the checkout ({2}\install.ps1).' 'Bu kopyada bu kurulum arac\u0131ndan ({1}) daha yeni olan HealthOS {0} var. {0} derlenip ba\u015flat\u0131l\u0131r. Daha yeni bir veritaban\u0131n\u0131n \u00fczerine eski bir s\u00fcr\u00fcm ge\u00e7irmeyin; kopyadaki kurulum arac\u0131n\u0131 kullan\u0131n ({2}\\install.ps1).') -f $Found, $Installer, $Dir)
}

function Select-Language {
    if ($Lang) { $script:InstallLang = $Lang.ToLowerInvariant(); return }
    $script:InstallLang = 'en'
    if ($script:Unattended) { return }
    $choice = Read-Menu 'Language / Dil' 'Language / Dil' 1 @('English', 'English', 'T\u00fcrk\u00e7e', 'T\u00fcrk\u00e7e')
    if ($choice -eq 2) { $script:InstallLang = 'tr' }
}

function Select-Platform {
    # All six platforms are listed. This script installs `windows`; the others are set up on
    # their own machine with install.sh (like install.sh refuses `windows`).
    $chosen = ''
    if ($Platform) {
        $chosen = $Platform.ToLowerInvariant()
    } else {
        $index = Read-Menu 'Where will HealthOS run?' 'HealthOS nerede \u00e7al\u0131\u015facak?' 5 @(
            'Linux server / VM (Debian, Ubuntu, Fedora...; Proxmox VM/LXC) - recommended for an always-on install',
            'Linux sunucu / sanal makine (Debian, Ubuntu, Fedora...; Proxmox VM/LXC) - s\u00fcrekli a\u00e7\u0131k kurulum i\u00e7in \u00f6nerilen',
            'Raspberry Pi / ARM64 board - 64-bit OS required; 4 GB+ RAM recommended; first build is slow',
            'Raspberry Pi / ARM64 kart - 64 bit i\u015fletim sistemi \u015fart; 4 GB+ RAM \u00f6nerilir; ilk derleme yava\u015f',
            'NAS (Synology Container Manager, QNAP Container Station, Unraid, TrueNAS SCALE) - set up on the NAS',
            'NAS (Synology Container Manager, QNAP Container Station, Unraid, TrueNAS SCALE) - NAS''ta kurulur',
            'macOS (Apple Silicon or Intel) with Docker Desktop, OrbStack or Colima - uses install.sh',
            'macOS (Apple Silicon ya da Intel), Docker Desktop, OrbStack ya da Colima ile - install.sh kullan\u0131l\u0131r',
            'Windows 10/11 with Docker Desktop (WSL 2) - this PC',
            'Windows 10/11, Docker Desktop (WSL 2) ile - bu bilgisayar',
            'Cloud VPS - like Linux; open the dashboard through an SSH tunnel',
            'Bulut VPS - Linux gibi; panel SSH t\u00fcneliyle a\u00e7\u0131l\u0131r')
        $chosen = $HealthOSPlatforms[$index - 1]
    }
    if ($chosen -ne 'windows') {
        Show-OtherPlatform $chosen
        Stop-Installer 2 ((M 'Platform {0} cannot be installed on this {1} computer with install.ps1. Run the installer on the target machine.' '{0} platformu bu {1} bilgisayar\u0131na install.ps1 ile kurulamaz. Kurulumu hedef makinede \u00e7al\u0131\u015ft\u0131r\u0131n.') -f $chosen, (Get-HostLabel))
    }
    $script:InstallPlatform = $chosen
}

function Show-OtherPlatform {
    param([string]$Chosen)
    $oneLiner = "curl -fsSL $(Get-InstallShUrl) | bash"
    switch ($Chosen) {
        'nas' {
            Say (M 'A NAS is set up through its own web interface: follow the NAS section of docs/INSTALL.md. Over SSH on the NAS you can run:' 'NAS kendi web aray\u00fcz\u00fcyle kurulur: docs/INSTALL.tr.md i\u00e7indeki NAS b\u00f6l\u00fcm\u00fcn\u00fc izleyin. NAS''ta SSH ile \u015funu \u00e7al\u0131\u015ft\u0131rabilirsiniz:')
            Say ('  ' + $oneLiner + ' -s -- --platform nas')
        }
        'vps' {
            Say (M 'Run this on the VPS over SSH; open the dashboard afterwards through an SSH tunnel (ssh -N -L 8000:127.0.0.1:8000 user@server):' 'Bunu VPS''te SSH ile \u00e7al\u0131\u015ft\u0131r\u0131n; paneli sonra SSH t\u00fcneliyle a\u00e7\u0131n (ssh -N -L 8000:127.0.0.1:8000 kullanici@sunucu):')
            Say ('  ' + $oneLiner)
        }
        default {
            Say ((M 'Run this on that machine ({0}):' 'Bunu o makinede ({0}) \u00e7al\u0131\u015ft\u0131r\u0131n:') -f $Chosen)
            Say ('  ' + $oneLiner)
        }
    }
}

function Get-DefaultMode {
    # Full for a new install (IP-2). A re-run keeps the mode of the existing .env: its
    # COMPOSE_FILE with the development override is a trial install.
    if (-not (Get-EnvValue 'COMPOSE_FILE')) { return 'full' }
    foreach ($entry in (Get-ComposeEntries)) {
        if ((ConvertTo-ComposeName $entry) -eq 'docker-compose.dev.yml') { return 'trial' }
    }
    return 'full'
}

function Select-Mode {
    if ($Mode) {
        $script:InstallMode = $Mode.ToLowerInvariant()
    } else {
        $default = Get-DefaultMode
        $preselected = 1
        if ($default -eq 'trial') { $preselected = 2 }
        if ($default -eq 'full' -and $script:EnvExisted -and (Get-EnvValue 'COMPOSE_FILE')) {
            Say (M 'The existing .env is a full install (COMPOSE_FILE without docker-compose.dev.yml); full mode is preselected. -Mode trial changes it.' 'Var olan .env tam kurulum (COMPOSE_FILE i\u00e7inde docker-compose.dev.yml yok); tam kip \u00f6nse\u00e7ili. -Mode trial ile de\u011fi\u015fir.')
        }
        $index = Read-Menu 'Mode' 'Kip' $preselected @(
            'Full - keep your data: production settings, daily encrypted backups; Google only if you choose it as a source',
            'Tam - verilerinizi saklay\u0131n: \u00fcretim ayarlar\u0131, g\u00fcnl\u00fck \u015fifreli yedek; Google yaln\u0131z kaynak olarak se\u00e7erseniz',
            'Trial - only to look around and leave: do not keep data in it, there are no backups',
            'Deneme - yaln\u0131z bak\u0131p \u00e7\u0131kmak i\u00e7in: veri saklamay\u0131n, yedek yok')
        $script:InstallMode = 'full'
        if ($index -eq 2) { $script:InstallMode = 'trial' }
    }
    Show-TrialWarning
}

function Show-TrialWarning {
    if ($script:InstallMode -ne 'trial') { return }
    Say-Warn (M 'Trial mode is only for looking around: do not keep data in it, there are no backups (development settings; the database listens on 127.0.0.1:5432). For real use re-run with -Mode full.' 'Deneme kipi yaln\u0131z bak\u0131p \u00e7\u0131kmak i\u00e7indir: veri saklamay\u0131n, yedek yok (geli\u015ftirme ayarlar\u0131; veritaban\u0131 127.0.0.1:5432''de dinler). Ger\u00e7ek kullan\u0131m i\u00e7in -Mode full ile yeniden \u00e7al\u0131\u015ft\u0131r\u0131n.')
}

function Select-Sources {
    # No source unless one is chosen, in both modes: Google is never assumed (IP-2). A source
    # the existing .env has on stays on through HEALTHOS_SOURCES (Update-EnvSettings).
    $list = @()
    if ($Sources) {
        $list = ConvertTo-SourceList $Sources $true
    } elseif ($GarminKeyFile -or $GoogleClientId -or $GoogleClientSecret -or $AppleReceiver -eq 'yes') {
        $list = @()
    } elseif (-not $script:Unattended) {
        $default = '4'
        Write-Host ''
        Write-Host (M 'Data sources (wearables) - pick one or more, e.g. 2,3' 'Veri kaynaklar\u0131 (giyilebilirler) - bir ya da daha fazla se\u00e7in, \u00f6rn. 2,3') -ForegroundColor Cyan
        Say ('  1) ' + (M 'Google Health API v4 (Fitbit, Pixel Watch, Google Health app) - needs an approved Google OAuth project and a public webhook' 'Google Health API v4 (Fitbit, Pixel Watch, Google Health uygulamas\u0131) - onayl\u0131 bir Google OAuth projesi ve herkese a\u00e7\u0131k webhook gerekir'))
        Say ('  2) ' + (M 'Garmin Connect Personal API - read-only pull; needs your Personal API key file' 'Garmin Connect Personal API - salt okunur \u00e7ekme; Personal API anahtar dosyan\u0131z gerekir'))
        Say ('  3) ' + (M 'Apple Watch / Apple Health - export.zip upload works as is; optional Health Auto Export receiver' 'Apple Watch / Apple Sa\u011fl\u0131k - export.zip y\u00fckleme haz\u0131r; iste\u011fe ba\u011fl\u0131 Health Auto Export al\u0131c\u0131s\u0131'))
        Say ('  4) ' + (M 'None for now - manual entries, empty dashboard' '\u015eimdilik hi\u00e7biri - elle giri\u015fler, bo\u015f panel'))
        while ($true) {
            $answer = Read-Answer (M 'Choose' 'Se\u00e7in') $default
            $parsed = ConvertTo-SourceList $answer $false
            if ($null -ne $parsed) { $list = $parsed; break }
            Say (M 'Enter numbers 1-4 separated by commas (4 alone for none).' '1-4 aras\u0131 numaralar\u0131 virg\u00fclle girin (hi\u00e7biri i\u00e7in yaln\u0131z 4).') Yellow
        }
    }
    # Flags imply their source.
    if ($GarminKeyFile -and $list -notcontains 'garmin') { $list += 'garmin' }
    if (($GoogleClientId -or $GoogleClientSecret) -and $list -notcontains 'google') { $list += 'google' }
    if ($AppleReceiver -eq 'yes' -and $list -notcontains 'apple') { $list += 'apple' }
    $script:InstallSources = @($list)
}

function Join-SourceList {
    # HEALTHOS_SOURCES form: google,garmin,apple order, or none.
    param([string[]]$Items)
    $ordered = @(foreach ($name in @('google', 'garmin', 'apple')) { if (@($Items) -contains $name) { $name } })
    if ($ordered.Count -eq 0) { return 'none' }
    return ($ordered -join ',')
}

function Get-ExistingSourceList {
    # The sources the existing .env has on (install.sh existing_sources). HEALTHOS_SOURCES when
    # set; before that key existed the app always ran Google, so Google counts as on when it is
    # configured or the install runs in full mode; Garmin and the Apple receiver count when
    # still switched on with their key file set. Read before anything is changed.
    if (-not $script:EnvExisted) { return , @() }
    $current = Get-EnvValue 'HEALTHOS_SOURCES'
    if ($current) {
        $parsed = ConvertTo-SourceList $current $false
        if ($null -eq $parsed) { return , @() }
        return , $parsed
    }
    $list = @()
    if ((Get-EnvValue 'GOOGLE_CLIENT_ID') -or (Get-DefaultMode) -eq 'full') { $list += 'google' }
    if ((Test-EnvOn (Get-EnvValue 'GARMIN_ENABLED')) -and (Get-EnvValue 'GARMIN_API_KEY_HOST_FILE')) { $list += 'garmin' }
    if ((Test-EnvOn (Get-EnvValue 'APPLE_RECEIVER_ENABLED')) -and (Get-EnvValue 'APPLE_RECEIVER_TOKEN_HOST_FILE')) { $list += 'apple' }
    return , $list
}

function Test-UsesSource {
    # A source in the HEALTHOS_SOURCES value being written (chosen or kept).
    param([string]$Name)
    return (@($script:SourcesSetting -split ',') -contains $Name)
}

function Add-DroppedSourceNote {
    # A source left on in .env although it was not chosen this time: kept, and said so.
    param([string[]]$Kept)
    if (-not $script:EnvExisted) { return }
    foreach ($item in @($Kept)) {
        if (@($script:InstallSources) -contains $item) { continue }
        Add-Note ((M '{0} was not selected but stays in HEALTHOS_SOURCES (nothing is switched off silently). To stop it, remove it from HEALTHOS_SOURCES in .env by hand.' '{0} se\u00e7ilmedi ama HEALTHOS_SOURCES i\u00e7inde kal\u0131yor (hi\u00e7bir kaynak sessizce kapat\u0131lmaz). Durdurmak i\u00e7in .env i\u00e7indeki HEALTHOS_SOURCES de\u011ferinden elle \u00e7\u0131kar\u0131n.') -f $item)
    }
}

function Select-SourceDetails {
    $script:GoogleId = $GoogleClientId
    $script:GoogleSecret = $GoogleClientSecret
    $script:GarminKey = $GarminKeyFile
    $script:AppleReceiverChoice = 'no'
    if ($AppleReceiver) { $script:AppleReceiverChoice = $AppleReceiver.ToLowerInvariant() }
    $script:WebhookHost = ''
    $script:AppleEndpoint = ''
    if ($script:InstallSources -contains 'google' -and -not $script:Unattended -and
            -not (Get-EnvValue 'GOOGLE_CLIENT_ID') -and -not $script:GoogleId) {
        Say ''
        Say (M 'Google: create an OAuth ''Web application'' client in Google Cloud (README step 3) with redirect URI' 'Google: Google Cloud''da ''Web uygulamas\u0131'' OAuth istemcisi olu\u015fturun (README 3. ad\u0131m); y\u00f6nlendirme URI''si')
        Say ('  ' + (Get-RedirectUri))
        $script:GoogleId = Read-Answer (M 'Client ID (empty: add later)' '\u0130stemci kimli\u011fi (bo\u015f: sonra eklenir)') ''
        if ($script:GoogleId -and -not $script:GoogleSecret) {
            $script:GoogleSecret = Read-Secret (M 'Client secret (hidden)' '\u0130stemci gizli anahtar\u0131 (gizli)')
        }
    }
    if ($script:InstallSources -contains 'garmin') {
        if (-not $script:GarminKey) {
            $script:GarminKey = Get-EnvValue 'GARMIN_API_KEY_HOST_FILE'
            if (-not $script:GarminKey) {
                $script:GarminKey = Join-Path (Join-Path (Join-Path (Get-UserHome) '.config') 'garmin') 'connect-personal-api-key'
            }
            $script:GarminKey = Read-Answer (M 'Garmin Personal API key file' 'Garmin Personal API anahtar dosyas\u0131') $script:GarminKey
        }
        $script:GarminKey = Resolve-UserPath $script:GarminKey
        $script:GarminPasted = ''
        if (-not (Test-Path -LiteralPath $script:GarminKey -PathType Leaf) -and -not $script:Unattended) {
            Say ((M '  {0} does not exist yet.' '  {0} hen\u00fcz yok.') -f $script:GarminKey)
            $script:GarminPasted = Read-Secret (M 'Paste your Garmin Personal API key (hidden; empty: skip Garmin)' 'Garmin Personal API anahtar\u0131n\u0131z\u0131 yap\u0131\u015ft\u0131r\u0131n (gizli; bo\u015f: Garmin atlan\u0131r)')
            if (-not $script:GarminPasted) {
                $script:InstallSources = @($script:InstallSources | Where-Object { $_ -ne 'garmin' })
                Add-Note (M 'Garmin was skipped (no key file). Re-run the installer with -Sources garmin once the key file exists.' 'Garmin atland\u0131 (anahtar dosyas\u0131 yok). Anahtar dosyas\u0131 haz\u0131r olunca kurulumu -Sources garmin ile yeniden \u00e7al\u0131\u015ft\u0131r\u0131n.')
            }
        }
        if ($script:InstallSources -contains 'garmin' -and -not $script:GarminPasted -and
                -not (Test-Path -LiteralPath $script:GarminKey -PathType Leaf)) {
            # No key file: continue with Garmin off (its mount would make `docker compose up` fail).
            Say-Warn ((M 'Garmin key file {0} does not exist; Garmin stays off.' 'Garmin anahtar dosyas\u0131 {0} yok; Garmin kapal\u0131 kal\u0131r.') -f $script:GarminKey)
            $script:InstallSources = @($script:InstallSources | Where-Object { $_ -ne 'garmin' })
            $script:GarminMissingKey = $script:GarminKey
            Add-Note ((M 'Garmin is off: the key file {0} does not exist yet. Save your Personal API key there (one line, readable only by you) and re-run the installer with -Sources garmin.' 'Garmin kapal\u0131: {0} anahtar dosyas\u0131 hen\u00fcz yok. Personal API anahtar\u0131n\u0131z\u0131 oraya kaydedin (tek sat\u0131r, yaln\u0131z siz okuyabilin) ve kurulumu -Sources garmin ile yeniden \u00e7al\u0131\u015ft\u0131r\u0131n.') -f $script:GarminKey)
        }
    }
    if ($script:InstallSources -contains 'apple' -and -not $AppleReceiver -and -not $script:Unattended) {
        Say ''
        Say (M 'Apple Health: export.zip uploads (System page) need nothing. The Health Auto Export receiver lets the iOS app push data itself; it needs an https address that reaches this machine.' 'Apple Sa\u011fl\u0131k: export.zip y\u00fckleme (Sistem sayfas\u0131) ayar istemez. Health Auto Export al\u0131c\u0131s\u0131 iOS uygulamas\u0131n\u0131n veriyi kendisinin g\u00f6ndermesini sa\u011flar; bu makineye ula\u015fan bir https adresi gerekir.')
        $script:AppleReceiverChoice = Read-YesNo (M 'Turn on the Health Auto Export receiver?' 'Health Auto Export al\u0131c\u0131s\u0131 a\u00e7\u0131ls\u0131n m\u0131?') 'no'
    }
    if ($script:AppleReceiverChoice -eq 'yes' -and -not $script:Unattended -and -not (Get-EnvValue 'APPLE_RECEIVER_ENDPOINT_URI')) {
        $script:AppleEndpoint = Read-Answer (M 'Receiver https URL ending in /webhooks/apple-health (empty: later)' 'Al\u0131c\u0131n\u0131n /webhooks/apple-health ile biten https adresi (bo\u015f: sonra)') ''
    }
    if ($script:InstallMode -eq 'full' -and $script:InstallSources -contains 'google' -and -not $script:Unattended -and
            -not (Get-EnvValue 'GOOGLE_HEALTH_WEBHOOK_ENDPOINT_URI')) {
        $answer = Read-Answer (M 'Public webhook host name, e.g. webhook.example.com (empty: later)' 'Herkese a\u00e7\u0131k webhook ana makine ad\u0131, \u00f6rn. webhook.example.com (bo\u015f: sonra)') ''
        $script:WebhookHost = (($answer -replace '^https://', '') -split '/')[0]
    }
}

function Resolve-UserPath {
    param([string]$Path)
    if ($Path -eq '~') { $Path = $HOME }
    if ($Path.StartsWith('~/') -or $Path.StartsWith('~\')) { $Path = Join-Path $HOME $Path.Substring(2) }
    return [System.IO.Path]::GetFullPath($ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Path))
}

function Select-HostJobs {
    $default = 'no'
    if ($script:InstallMode -eq 'full') { $default = 'yes' }
    if ($Backups) { $script:BackupsChoice = $Backups.ToLowerInvariant() } else {
        $script:BackupsChoice = Read-YesNo (M 'Daily encrypted backup at 03:30 (Task Scheduler)?' 'Her g\u00fcn 03:30''da \u015fifreli yedek (G\u00f6rev Zamanlay\u0131c\u0131s\u0131)?') $default
    }
    if ($Autostart) { $script:AutostartChoice = $Autostart.ToLowerInvariant() } else {
        $script:AutostartChoice = Read-YesNo (M 'Start Docker Desktop (and HealthOS) when you sign in?' 'Oturum a\u00e7\u0131l\u0131nca Docker Desktop (ve HealthOS) ba\u015flas\u0131n m\u0131?') 'yes'
    }
    if ($Umay) { $script:UmayChoice = $Umay.ToLowerInvariant() } else {
        $script:UmayChoice = Read-YesNo (M 'Umay bridge as a sign-in task (needs the Codex CLI signed in to ChatGPT)?' 'Umay k\u00f6pr\u00fcs\u00fc oturum g\u00f6revi olarak (ChatGPT''ye giri\u015f yapm\u0131\u015f Codex CLI gerekir)?') 'no'
    }
    # Explicit flags must be honoured or fail; defaults may be dropped with a warning.
    $script:BackupsExplicit = [bool]$Backups
    $script:UmayExplicit = [bool]$Umay
}

function Get-ProfileSexValue {
    # HEALTHOS_PROFILE_SEX as the app reads it: trimmed, any case.
    return (Get-EnvValue 'HEALTHOS_PROFILE_SEX').Trim().ToLowerInvariant()
}

function Select-ProfileSex {
    # The profile's sex (HEALTHOS_PROFILE_SEX), the same question as install.sh. It only picks the
    # dashboard's body figure. Skip is the default and writes nothing; nothing is guessed. An
    # answer already in .env is not asked again (it is changed in the dashboard).
    $script:ProfileSexChoice = 'skip'
    if ($ProfileSex) { $script:ProfileSexChoice = $ProfileSex.ToLowerInvariant(); return }
    if ($script:Unattended -or (Get-ProfileSexValue)) { return }
    Say ''
    Say (M 'The profile''s sex only picks the body figure shown on the overview; you can change it later in the dashboard. Skip leaves it not set; nothing is guessed.' 'Profil cinsiyeti yaln\u0131z genel bak\u0131\u015fta g\u00f6sterilen beden fig\u00fcr\u00fcn\u00fc se\u00e7er; sonra panelden de\u011fi\u015ftirebilirsiniz. Atla: belirtilmemi\u015f kal\u0131r; hi\u00e7bir \u015fey tahmin edilmez.')
    $choice = Read-Menu 'Profile sex' 'Profil cinsiyeti' 1 @('Skip - leave it not set', 'Atla - belirtilmemi\u015f kals\u0131n', 'Male', 'Erkek', 'Female', 'Kad\u0131n')
    $script:ProfileSexChoice = @('skip', 'male', 'female')[$choice - 1]
}

function Get-ProfileSexPlan {
    if (Get-ProfileSexValue) { return (M 'already set in .env, kept (change it in the dashboard)' '.env i\u00e7inde zaten var, korunur (panelden de\u011fi\u015ftirin)') }
    if ($script:ProfileSexChoice -eq 'skip') { return (M 'skip (not set)' 'atla (belirtilmedi)') }
    return $script:ProfileSexChoice
}

function Set-EnvProfileSex {
    # Like Set-EnvGiven: written only when empty. An answer already in .env is never replaced; the
    # app applied it once, so a different answer is made in the dashboard, not here.
    param([string]$Value)
    $current = Get-ProfileSexValue
    if (-not $current) {
        Write-EnvKey 'HEALTHOS_PROFILE_SEX' $Value
    } elseif ($current -cne $Value) {
        Add-Note (M 'HEALTHOS_PROFILE_SEX already has a value in .env; the new one was not written. Change the profile in the dashboard (overview, under the body figure).' 'HEALTHOS_PROFILE_SEX i\u00e7in .env i\u00e7inde zaten bir de\u011fer var; yenisi yaz\u0131lmad\u0131. Profili panelden de\u011fi\u015ftirin (genel bak\u0131\u015f, beden fig\u00fcr\u00fcn\u00fcn alt\u0131nda).')
    }
}

# ---------------------------------------------------------------------------------------------
# Preflight

function Get-FreeBytes {
    param([string]$Path)
    try {
        $root = [System.IO.Path]::GetPathRoot([System.IO.Path]::GetFullPath($Path))
        return [int64](New-Object System.IO.DriveInfo($root)).AvailableFreeSpace
    } catch {
        return $null
    }
}

function Invoke-Preflight {
    Say-Step (M 'Checking this computer' 'Bilgisayar denetleniyor')
    $version = [System.Environment]::OSVersion.Version
    if ((Test-IsWindowsHost) -and $version.Major -eq 10 -and $version.Build -lt 19045) {
        Say-Warn ((M 'Windows build {0}: Docker Desktop needs Windows 10 22H2 (build 19045) or Windows 11. Run Windows Update first.' 'Windows derlemesi {0}: Docker Desktop Windows 10 22H2 (derleme 19045) ya da Windows 11 ister. \u00d6nce Windows Update \u00e7al\u0131\u015ft\u0131r\u0131n.') -f $version.Build)
    }
    $free = Get-FreeBytes $script:RepoDir
    if ($null -ne $free) {
        $gib = [math]::Round($free / 1GB, 1)
        if ($free -lt 10GB) {
            Say-Warn ((M 'only {0} GiB free on the drive of {1}; images, the database and backups need 10 GiB or more. Free some space (Disk Cleanup) or choose another -Dir.' '{1} s\u00fcr\u00fcc\u00fcs\u00fcnde yaln\u0131z {0} GiB bo\u015f; imajlar, veritaban\u0131 ve yedekler i\u00e7in 10 GiB ya da daha fazlas\u0131 gerekir. Yer a\u00e7\u0131n (Disk Temizleme) ya da ba\u015fka bir -Dir se\u00e7in.') -f $gib, $script:RepoDir)
        } else {
            Say ((M '  Disk: {0} GiB free' '  Disk: {0} GiB bo\u015f') -f $gib)
        }
    }
    if (Find-Tool 'git') {
        Say (M '  git: found' '  git: var')
    } else {
        Say-Warn (M 'git was not found; updates (git pull) need it: winget install -e --id Git.Git' 'git bulunamad\u0131; g\u00fcncellemeler (git pull) i\u00e7in gerekli: winget install -e --id Git.Git')
    }
    if ($DryRun -and -not $NoStart) {
        Say-Plan (M 'would check Docker Desktop (installed, running, WSL 2 backend, Compose v2) and start Docker Desktop if it is not running' 'Docker Desktop denetlenirdi (kurulu, \u00e7al\u0131\u015f\u0131yor, WSL 2 altyap\u0131s\u0131, Compose v2) ve \u00e7al\u0131\u015fm\u0131yorsa ba\u015flat\u0131l\u0131rd\u0131')
    }
}

function Test-HostJobTools {
    # Tools the chosen host jobs need. An explicit -Backups yes / -Umay yes stops with exit 2
    # when they are missing; a default is dropped with a warning.
    if ($script:BackupsChoice -eq 'yes' -and (-not (Find-Tool 'age') -or -not (Find-Tool 'age-keygen'))) {
        $hint = M 'age is needed for encrypted backups: winget install -e --id FiloSottile.age (then open a new PowerShell window)' '\u015eifreli yedekler i\u00e7in age gerekli: winget install -e --id FiloSottile.age (sonra yeni bir PowerShell penceresi a\u00e7\u0131n)'
        if ($DryRun) {
            Say-Warn $hint
        } elseif ($script:BackupsExplicit) {
            Stop-Installer 2 $hint
        } else {
            Say-Warn $hint
            Add-Note (M 'Backups were skipped (age is not installed). Install age and re-run the installer with -Backups yes.' 'Yedekler atland\u0131 (age kurulu de\u011fil). age''i kurup kurulumu -Backups yes ile yeniden \u00e7al\u0131\u015ft\u0131r\u0131n.')
            $script:BackupsChoice = 'no'
        }
    }
    if ($script:UmayChoice -eq 'yes') {
        $missing = @()
        foreach ($tool in @('codex', 'node', 'uv')) { if (-not (Find-Tool $tool)) { $missing += $tool } }
        if ($missing.Count -gt 0) {
            $hint = (M 'The Umay bridge needs {0}: winget install -e --id OpenJS.NodeJS.LTS; npm install -g @openai/codex; codex login; winget install -e --id astral-sh.uv (see docs/legacy/WINDOWS.md).' 'Umay k\u00f6pr\u00fcs\u00fc i\u00e7in {0} gerekli: winget install -e --id OpenJS.NodeJS.LTS; npm install -g @openai/codex; codex login; winget install -e --id astral-sh.uv (docs/legacy/WINDOWS.md''ye bak\u0131n).') -f ($missing -join ', ')
            if ($DryRun) {
                Say-Warn $hint
            } elseif ($script:UmayExplicit) {
                Stop-Installer 2 $hint
            } else {
                Say-Warn $hint
                Add-Note (M 'The Umay bridge was skipped (tools missing, see above).' 'Umay k\u00f6pr\u00fcs\u00fc atland\u0131 (ara\u00e7lar eksik, yukar\u0131ya bak\u0131n).')
                $script:UmayChoice = 'no'
            }
        }
    }
}

function Find-DockerDesktopExe {
    foreach ($base in @($env:ProgramFiles, $env:ProgramW6432)) {
        if (-not $base) { continue }
        $candidate = Join-Path $base 'Docker\Docker\Docker Desktop.exe'
        if (Test-Path -LiteralPath $candidate -PathType Leaf) { return $candidate }
    }
    return $null
}

function Test-DockerEngine {
    $docker = Find-Tool 'docker'
    if (-not $docker) { return $false }
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & $docker info --format '{{.ServerVersion}}' 2>$null | Out-Null
        return ($LASTEXITCODE -eq 0)
    } catch {
        return $false
    } finally {
        $ErrorActionPreference = $previous
    }
}

function Test-Docker {
    $desktop = Find-DockerDesktopExe
    $docker = Find-Tool 'docker'
    if (-not $docker -and -not $desktop) {
        Stop-Installer 2 (M 'Docker Desktop is not installed. Install it with: winget install -e --id Docker.DockerDesktop (needs administrator rights and usually a restart), start it once, keep "Use the WSL 2 based engine", then run the installer again in a new PowerShell window.' 'Docker Desktop kurulu de\u011fil. \u015eununla kurun: winget install -e --id Docker.DockerDesktop (y\u00f6netici izni ve genellikle yeniden ba\u015flatma gerekir), bir kez ba\u015flat\u0131n, "Use the WSL 2 based engine" se\u00e7ili kals\u0131n, sonra kurulumu yeni bir PowerShell penceresinde yeniden \u00e7al\u0131\u015ft\u0131r\u0131n.')
    }
    $wsl = Find-Tool 'wsl'
    $wslOk = $false
    if ($wsl) {
        $previous = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try { & $wsl --status 2>$null | Out-Null; $wslOk = ($LASTEXITCODE -eq 0) } catch { $wslOk = $false } finally { $ErrorActionPreference = $previous }
    }
    if (-not $wslOk) {
        Say-Warn (M 'WSL 2 does not answer (wsl --status). Docker Desktop needs it: run "wsl --install" (or "wsl --update") as administrator and restart Windows.' 'WSL 2 yan\u0131t vermiyor (wsl --status). Docker Desktop i\u00e7in gerekli: y\u00f6netici olarak "wsl --install" (ya da "wsl --update") \u00e7al\u0131\u015ft\u0131r\u0131p Windows''u yeniden ba\u015flat\u0131n.')
    }
    if (-not (Test-DockerEngine)) {
        if ($desktop) {
            Say (M 'Docker Desktop is not running; starting it (this can take a minute)...' 'Docker Desktop \u00e7al\u0131\u015fm\u0131yor; ba\u015flat\u0131l\u0131yor (bir dakika s\u00fcrebilir)...')
            Start-Process -FilePath $desktop | Out-Null
            for ($i = 0; $i -lt 60 -and -not (Test-DockerEngine); $i++) { Start-Sleep -Seconds 5 }
        }
        if (-not (Test-DockerEngine)) {
            Stop-Installer 2 (M 'The Docker engine is not running. Start Docker Desktop, wait until it says "Engine running", then run the installer again. If Docker Desktop reports a WSL error: wsl --update (administrator) and restart.' 'Docker motoru \u00e7al\u0131\u015fm\u0131yor. Docker Desktop''u ba\u015flat\u0131n, "Engine running" yaz\u0131s\u0131n\u0131 bekleyin, sonra kurulumu yeniden \u00e7al\u0131\u015ft\u0131r\u0131n. Docker Desktop WSL hatas\u0131 verirse: wsl --update (y\u00f6netici) ve yeniden ba\u015flatma.')
        }
    }
    $docker = Find-Tool 'docker'
    $kernel = ''
    $composeOk = $false
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $kernel = (& $docker info --format '{{.KernelVersion}}' 2>$null | Out-String).Trim()
        & $docker compose version 2>$null | Out-Null
        $composeOk = ($LASTEXITCODE -eq 0)
    } finally {
        $ErrorActionPreference = $previous
    }
    if (-not $composeOk) {
        Stop-Installer 2 (M 'docker compose (Compose v2) is missing; update Docker Desktop.' 'docker compose (Compose v2) yok; Docker Desktop''u g\u00fcncelleyin.')
    }
    if ($kernel -and $kernel -notmatch 'WSL2') {
        Say-Warn ((M 'Docker reports kernel {0}; the WSL 2 backend is recommended (Docker Desktop > Settings > General).' 'Docker \u00e7ekirde\u011fi {0}; WSL 2 altyap\u0131s\u0131 \u00f6nerilir (Docker Desktop > Settings > General).') -f $kernel)
    }
    Say (M 'Docker Desktop: running, Compose v2 available' 'Docker Desktop: \u00e7al\u0131\u015f\u0131yor, Compose v2 var')
}

# ---------------------------------------------------------------------------------------------
# .env

function New-RandomBytes {
    param([int]$Count)
    $bytes = New-Object byte[] $Count
    $generator = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try { $generator.GetBytes($bytes) } finally { $generator.Dispose() }
    return , $bytes
}

function New-HexSecret {
    return -join ((New-RandomBytes 32) | ForEach-Object { $_.ToString('x2') })
}

function New-UrlSafeSecret {
    # Like Python's secrets.token_urlsafe(32): 43 characters, no padding.
    return ([System.Convert]::ToBase64String((New-RandomBytes 32))).Replace('+', '-').Replace('/', '_').TrimEnd('=')
}

function New-FernetKey {
    # Fernet.generate_key(): urlsafe base64 of 32 random bytes, with padding (44 characters).
    return ([System.Convert]::ToBase64String((New-RandomBytes 32))).Replace('+', '-').Replace('/', '_')
}

function Read-EnvLines {
    $envFile = Join-Path $script:RepoDir '.env'
    $script:EnvExisted = Test-Path -LiteralPath $envFile -PathType Leaf
    $source = Join-Path $script:RepoDir '.env.example'
    if ($script:EnvExisted) { $source = $envFile }
    $text = [System.IO.File]::ReadAllText($source)
    $lines = New-Object System.Collections.Generic.List[string]
    foreach ($line in ($text -replace "`r", '').Split("`n")) { $lines.Add($line) }
    while ($lines.Count -gt 0 -and $lines[$lines.Count - 1] -eq '') { $lines.RemoveAt($lines.Count - 1) }
    $script:EnvLines = $lines
    $script:EnvSet = New-Object System.Collections.Generic.List[string]
    $script:EnvAppendedHeader = $false
}

function Find-EnvLine {
    # `export KEY=value` counts as KEY too (Compose reads it), so a key is never added twice.
    param([string]$Name)
    $pattern = '^\s*(export\s+)?' + [regex]::Escape($Name) + '\s*='
    for ($i = $script:EnvLines.Count - 1; $i -ge 0; $i--) {
        if ($script:EnvLines[$i] -match $pattern) { return $i }
    }
    return -1
}

function Get-EnvValue {
    # Last plain KEY=value, one pair of quotes removed, never evaluated (same rule as backup.sh).
    param([string]$Name)
    if ($null -eq $script:EnvLines) { return '' }
    $index = Find-EnvLine $Name
    if ($index -lt 0) { return '' }
    $value = ($script:EnvLines[$index] -replace ('^\s*(export\s+)?' + [regex]::Escape($Name) + '\s*=\s*'), '').Trim()
    $value = $value -replace '^["'']', ''
    $value = $value -replace '["'']$', ''
    return $value
}

function Format-EnvValue {
    # Values with spaces, backslashes or # are single-quoted (Compose reads them literally).
    param([string]$Value)
    if ($Value -match '[\s\\#"]' -and $Value -notmatch "'") { return "'" + $Value + "'" }
    return $Value
}

function Write-EnvKey {
    # Replaces the last assignment of the key, or appends it under one header.
    param([string]$Name, [string]$Value)
    $line = $Name + '=' + (Format-EnvValue $Value)
    $index = Find-EnvLine $Name
    if ($index -ge 0) {
        # An `export ` prefix is kept.
        if ($script:EnvLines[$index] -match '^\s*export\s+') { $line = 'export ' + $line }
        $script:EnvLines[$index] = $line
    } else {
        if (-not $script:EnvAppendedHeader) {
            $stamp = [System.DateTime]::UtcNow.ToString("yyyy'-'MM'-'dd'T'HH':'mm':'ss'Z'", [System.Globalization.CultureInfo]::InvariantCulture)
            $script:EnvLines.Add('')
            $script:EnvLines.Add("# Added by install.ps1 $stamp")
            $script:EnvAppendedHeader = $true
        }
        $script:EnvLines.Add($line)
    }
    if ($script:EnvSet -notcontains $Name) { $script:EnvSet.Add($Name) }
}

function Set-EnvSecret {
    # A secret: generated only when missing or empty; an existing one is never rotated.
    param([string]$Name, [string]$Value)
    if (-not (Get-EnvValue $Name)) { Write-EnvKey $Name $Value }
}

function Set-EnvManaged {
    # Installer-managed keys (COMPOSE_FILE and its separator, HEALTHOS_SOURCES) follow the
    # chosen mode and sources; a copy of the old .env stays in the .env backup directory.
    param([string]$Name, [string]$Value)
    $current = Get-EnvValue $Name
    if ($current -cne $Value) {
        Write-EnvKey $Name $Value
        if ($current -and $script:EnvExisted) {
            Add-Note ((M '{0} changed from ''{1}'' to ''{2}'' (a copy of the old .env is kept in {3}).' '{0} ''{1}'' de\u011ferinden ''{2}'' de\u011ferine de\u011fi\u015fti (eski .env''in bir kopyas\u0131 {3} i\u00e7inde sakl\u0131).') -f $Name, $current, $Value, (Get-EnvBackupDir))
        }
    }
}

function Test-EnvOn {
    # An enable flag is off when empty or false/0/no/off (any case); anything else is left as
    # it is and counts as on. The same rule as install.sh.
    param([string]$Value)
    $text = ([string]$Value).Trim().ToLowerInvariant()
    return -not ($text -eq '' -or @('false', '0', 'no', 'off') -contains $text)
}

function Set-EnvEnable {
    # Turns a source on (empty, false, 0, no or off -> true); never turns anything off.
    param([string]$Name)
    if (-not (Test-EnvOn (Get-EnvValue $Name))) { Write-EnvKey $Name 'true' }
}

function Set-EnvGiven {
    # A value you typed: filled when empty; never replaces an existing one.
    param([string]$Name, [string]$Value)
    if (-not $Value) { return }
    $current = Get-EnvValue $Name
    if (-not $current) {
        Write-EnvKey $Name $Value
    } elseif ($current -cne $Value) {
        Add-Note ((M '{0} already has a value in .env; the new one was not written.' '{0} i\u00e7in .env i\u00e7inde zaten bir de\u011fer var; yenisi yaz\u0131lmad\u0131.') -f $Name)
    }
}

function Get-RedirectUri {
    $uri = Get-EnvValue 'GOOGLE_REDIRECT_URI'
    if ($uri) { return $uri }
    return "http://localhost:$(Get-AppPort)/auth/google/callback"
}

function Get-AppPort {
    $port = Get-EnvValue 'APP_PORT'
    if ($port -match '^[0-9]+$') { return $port }
    return '8000'
}

function Get-ComposeEntries {
    # The existing COMPOSE_FILE as a list, split with the existing COMPOSE_PATH_SEPARATOR
    # (';', the Windows default, when none is set).
    $separator = Get-EnvValue 'COMPOSE_PATH_SEPARATOR'
    if (-not $separator) { $separator = ';' }
    $entries = @()
    foreach ($entry in (Get-EnvValue 'COMPOSE_FILE').Split($separator)) {
        if ($entry.Trim() -ne '') { $entries += $entry.Trim() }
    }
    return , $entries
}

function ConvertTo-ComposeName {
    # ./docker-compose.yml and .\docker-compose.yml name the same file as docker-compose.yml.
    param([string]$Entry)
    return ($Entry -replace '^(\.[\\/])+', '')
}

function Get-ComposeFiles {
    # The files the installer manages (base file, the trial override, each source mount whose
    # source is on and whose host path is set, so `up` cannot fail on a missing mount),
    # then every other file of the existing COMPOSE_FILE in its original order (kept, never
    # dropped). Without a COMPOSE_FILE, Compose loaded docker-compose.override.yml by itself, so
    # it is kept as well. Joined with ';' (Windows separator).
    $files = @('docker-compose.yml')
    if ($script:InstallMode -ne 'full') { $files += 'docker-compose.dev.yml' }
    # Garmin follows the HEALTHOS_SOURCES being written (chosen, or kept from the existing .env, where
    # an .env older than that key counts the older GARMIN_ENABLED switch); GARMIN_ENABLED is never written.
    if ((Test-UsesSource 'garmin') -and (Get-EnvValue 'GARMIN_API_KEY_HOST_FILE')) {
        $files += 'docker-compose.garmin.yml'
    }
    if ((Test-UsesSource 'apple') -and (Test-EnvOn (Get-EnvValue 'APPLE_RECEIVER_ENABLED')) -and
            (Get-EnvValue 'APPLE_RECEIVER_TOKEN_HOST_FILE')) {
        $files += 'docker-compose.apple.yml'
    }
    $existing = Get-ComposeEntries
    if ($existing.Count -eq 0) {
        if (Test-Path -LiteralPath (Join-Path $script:RepoDir 'docker-compose.override.yml') -PathType Leaf) {
            $existing = @('docker-compose.override.yml')
        }
    }
    foreach ($file in $existing) {
        if ($HealthOSManagedCompose -notcontains (ConvertTo-ComposeName $file) -and $files -notcontains $file) {
            $files += $file
        }
    }
    return ($files -join ';')
}

function Update-EnvSettings {
    Read-EnvLines
    # HEALTHOS_SOURCES (IP-2): the chosen sources plus every source the existing .env still has
    # on; a source is never switched off silently.
    $kept = Get-ExistingSourceList
    $script:SourcesSetting = Join-SourceList (@($script:InstallSources) + @($kept))
    Set-EnvSecret 'POSTGRES_PASSWORD' (New-HexSecret)
    # An older owner-operated .env needs the operator to select a restricted role before migration.
    if (-not $script:EnvExisted -or (Get-EnvValue 'POSTGRES_APP_USER')) {
        Set-EnvSecret 'POSTGRES_APP_PASSWORD' (New-HexSecret)
    }
    Set-EnvSecret 'APP_UI_TOKEN' (New-UrlSafeSecret)
    # Google values only when Google is one of the sources: full mode runs without Google.
    if (Test-UsesSource 'google') {
        Set-EnvSecret 'GOOGLE_TOKEN_ENCRYPTION_KEY' (New-FernetKey)
        Set-EnvGiven 'GOOGLE_CLIENT_ID' $script:GoogleId
        Set-EnvGiven 'GOOGLE_CLIENT_SECRET' $script:GoogleSecret
    }
    if ($script:InstallMode -eq 'full' -and (Test-UsesSource 'google')) {
        Set-EnvSecret 'GOOGLE_HEALTH_WEBHOOK_AUTHORIZATION' ('Bearer ' + (New-UrlSafeSecret))
        if ($script:WebhookHost) {
            Set-EnvGiven 'GOOGLE_HEALTH_WEBHOOK_ENDPOINT_URI' "https://$($script:WebhookHost)/webhooks/google-health"
        }
    }
    if ($script:InstallSources -contains 'garmin') {
        if ($GarminKeyFile) {
            # An explicit -GarminKeyFile replaces the path (the old .env is copied first).
            Set-EnvManaged 'GARMIN_API_KEY_HOST_FILE' $script:GarminKey
        } else {
            Set-EnvGiven 'GARMIN_API_KEY_HOST_FILE' $script:GarminKey
        }
    }
    if ($script:AppleReceiverChoice -eq 'yes') {
        Set-EnvGiven 'APPLE_RECEIVER_TOKEN_HOST_FILE' (Get-AppleTokenPath)
        Set-EnvEnable 'APPLE_RECEIVER_ENABLED'
        Set-EnvGiven 'APPLE_RECEIVER_ENDPOINT_URI' $script:AppleEndpoint
    }
    if ($script:UmayChoice -eq 'yes') {
        # Written here once (only when missing or empty), never by the bridge task: the task
        # reads them and never rewrites .env.
        Set-EnvSecret 'CODEX_BRIDGE_TOKEN' (New-UrlSafeSecret)
        Set-EnvSecret 'CODEX_BRIDGE_URL' 'wss://host.docker.internal:8766'
    }
    if (@('male', 'female') -contains $script:ProfileSexChoice) { Set-EnvProfileSex $script:ProfileSexChoice }
    # Read the old list with the old separator before the separator becomes ';'.
    $composeFiles = Get-ComposeFiles
    Set-EnvManaged 'COMPOSE_PATH_SEPARATOR' ';'
    Set-EnvManaged 'COMPOSE_FILE' $composeFiles
    Set-EnvManaged 'HEALTHOS_SOURCES' $script:SourcesSetting
    Add-DroppedSourceNote $kept
}

function Write-EnvFile {
    $utf8 = New-Object System.Text.UTF8Encoding($false)
    $text = (($script:EnvLines.ToArray()) -join "`n") + "`n"
    $envFile = Join-Path $script:RepoDir '.env'
    Say-Step (M 'Configuration (.env)' 'Yap\u0131land\u0131rma (.env)')
    if ($DryRun) {
        $out = $EnvOut
        if (-not $out) { $out = Join-Path $script:RepoDir '.env.dry-run' }
        $out = Resolve-UserPath $out
        if ($out -eq $envFile) { Stop-Installer 2 (M '-EnvOut must not be the real .env.' '-EnvOut ger\u00e7ek .env olamaz.') }
        if ((Split-Path -Leaf $out) -like '*.env.bak-*') {
            Stop-Installer 2 ((M '-EnvOut must not be a .env.bak-* copy: {0}' '-EnvOut bir .env.bak-* kopyas\u0131 olamaz: {0}') -f $out)
        }
        $marker = '# install.ps1 -DryRun: the .env it would write. For installer preview only.'
        if (Test-Path -LiteralPath $out) {
            $first = ''
            try { $first = ([System.IO.File]::ReadAllLines($out) | Select-Object -First 1) } catch { $first = '' }
            if ($first -ne $marker -and $first -ne '# install.ps1 -DryRun: the .env it would write. Not used by Docker.') {
                Stop-Installer 2 ((M '{0} exists and is not an earlier dry-run preview; it is not overwritten. Choose another -EnvOut.' '{0} var ve \u00f6nceki bir deneme \u00f6nizlemesi de\u011fil; \u00fczerine yaz\u0131lmaz. Ba\u015fka bir -EnvOut se\u00e7in.') -f $out)
            }
        }
        if (-not $script:EnvExisted) {
            Say-Plan ((M 'would create {0} from .env.example (readable only by you)' '.env.example''dan {0} olu\u015fturulurdu (yaln\u0131z siz okuyabilirsiniz)') -f $envFile)
        } elseif ($script:EnvSet.Count -gt 0) {
            Say-Plan ((M 'would copy .env to {0} (readable only by you), then fill only missing or empty keys and update the selections' '.env, {0} olarak kopyalan\u0131r (yaln\u0131z siz okuyabilirsiniz), sonra yaln\u0131z eksik veya bo\u015f anahtarlar doldurulup se\u00e7imler g\u00fcncellenirdi') -f (Join-Path (Get-EnvBackupDir) ((Get-EnvBackupPrefix) + '<UTC stamp>')))
        }
        Copy-LegacyEnvBackup
        if ($script:EnvExisted) { Protect-EnvFiles }
        # The preview holds the same secrets: it is readable only by you as well.
        Write-PrivateBytes -Path $out -Bytes $utf8.GetBytes($marker + "`n" + $text) -Existing
        $script:EnvResult = $out
        Say ((M '  Preview written to {0} (readable only by you; the real .env is untouched).' '  \u00d6nizleme {0} dosyas\u0131na yaz\u0131ld\u0131 (yaln\u0131z siz okuyabilirsiniz; ger\u00e7ek .env''e dokunulmad\u0131).') -f $out)
        return
    }
    $script:EnvResult = $envFile
    # Replace preserves the target ACL. Narrow it before writing any new content.
    if ($script:EnvExisted -and $script:EnvSet.Count -gt 0) { Set-HealthOSPrivateAcl -Path $envFile }
    Copy-LegacyEnvBackup
    if (-not $script:EnvExisted) {
        $temporary = Join-Path $script:RepoDir ('.env.install-' + [System.IO.Path]::GetRandomFileName().Replace('.', ''))
        Write-PrivateBytes -Path $temporary -Bytes $utf8.GetBytes($text)
        [System.IO.File]::Move($temporary, $envFile)
        Say (M '  Created .env from .env.example (readable only by you).' '  .env, .env.example''dan olu\u015fturuldu (yaln\u0131z siz okuyabilirsiniz).')
    } elseif ($script:EnvSet.Count -gt 0) {
        # The copy goes outside the checkout (IP-8/5), into a directory readable only by you.
        Initialize-EnvBackupDir
        $stamp = [System.DateTime]::UtcNow.ToString("yyyyMMdd'T'HHmmss'Z'", [System.Globalization.CultureInfo]::InvariantCulture)
        $base = Join-Path (Get-EnvBackupDir) ((Get-EnvBackupPrefix) + $stamp)
        $backup = $base
        $n = 1
        while (Test-Path -LiteralPath $backup) { $n++; $backup = "$base-$n" }
        # A byte-for-byte copy, created new (never over an existing file), readable only by you.
        Write-PrivateBytes -Path $backup -Bytes ([System.IO.File]::ReadAllBytes($envFile))
        $script:EnvBackup = $backup
        Say ((M '  Copied the existing .env to {0} (kept forever, readable only by you).' '  Var olan .env {0} olarak kopyaland\u0131 (silinmez, yaln\u0131z siz okuyabilirsiniz).') -f $backup)
        $temporary = Join-Path $script:RepoDir ('.env.install-' + [System.IO.Path]::GetRandomFileName().Replace('.', ''))
        Write-PrivateBytes -Path $temporary -Bytes $utf8.GetBytes($text)
        [System.IO.File]::Replace($temporary, $envFile, [NullString]::Value)
        # Reapply the private ACL and check it with the other .env files below.
        Set-HealthOSPrivateAcl -Path $envFile
        Say (M '  Filled only missing or empty keys; existing values were not changed.' '  Yaln\u0131z eksik veya bo\u015f anahtarlar dolduruldu; var olan de\u011ferler de\u011fi\u015ftirilmedi.')
    } else {
        Say (M '  .env already complete; not modified.' '  .env zaten tam; de\u011fi\u015ftirilmedi.')
    }
    Protect-EnvFiles
    if ($script:EnvSet.Count -gt 0) {
        Say ((M '  Keys set: {0}' '  Ayarlanan anahtarlar: {0}') -f ($script:EnvSet -join ' '))
    }
}

function Get-EnvBackupDir {
    # New .env copies live outside the checkout, in a per-user directory (install.sh uses
    # ~/.local/state/healthos/env-backups, as does PowerShell 7 on macOS/Linux here).
    if ((Test-IsWindowsHost) -and $env:LOCALAPPDATA) {
        return (Join-Path (Join-Path $env:LOCALAPPDATA 'HealthOS') 'env-backups')
    }
    return (Join-Path (Join-Path (Join-Path (Join-Path $HOME '.local') 'state') 'healthos') 'env-backups')
}

function Get-EnvBackupPrefix {
    # <slug>.env.bak- where the slug is this checkout's full path with the drive colon and the
    # separators turned into '_' (leading separators dropped; install.sh: /srv/healthos ->
    # srv_healthos), so the copies of several checkouts never mix.
    $path = [System.IO.Path]::GetFullPath($script:RepoDir)
    $slug = (($path -replace '^[\\/]+', '') -replace '[:\\/]+', '_').TrimEnd('_')
    return ($slug + '.env.bak-')
}

function Initialize-EnvBackupDir {
    # Created readable only by you; an existing directory readable by others is narrowed.
    $dir = Get-EnvBackupDir
    if (-not (Test-Path -LiteralPath $dir -PathType Container)) {
        Initialize-PrivateDirectory $dir
    } elseif (Get-HealthOSAclProblem $dir) {
        Set-HealthOSPrivateAcl -Path $dir -Directory
    }
}

function Test-SameContent {
    param([string]$Path, [byte[]]$Bytes)
    $existing = [System.IO.File]::ReadAllBytes($Path)
    if ($existing.Length -ne $Bytes.Length) { return $false }
    return ([System.Convert]::ToBase64String($existing) -ceq [System.Convert]::ToBase64String($Bytes))
}

function Get-LegacyEnvBackupList {
    # The .env.bak-* copies earlier versions left next to .env.
    return , @(Get-ChildItem -LiteralPath $script:RepoDir -Filter '.env.bak-*' -Force -File -ErrorAction SilentlyContinue |
            Sort-Object Name)
}

function Copy-LegacyEnvBackup {
    # Each .env.bak-* next to .env is copied into the backup directory under this checkout's
    # prefix, readable only by you. The original is never moved, changed or deleted, and no
    # file is overwritten: the same name with the same bytes is already there (skipped), the
    # same name with other bytes gets -2, -3, ...
    $legacy = Get-LegacyEnvBackupList
    if ($legacy.Count -eq 0) { return }
    $prefix = Get-EnvBackupPrefix
    foreach ($item in $legacy) {
        $bytes = [System.IO.File]::ReadAllBytes($item.FullName)
        $base = Join-Path (Get-EnvBackupDir) ($prefix + $item.Name.Substring('.env.bak-'.Length))
        $target = $base
        $n = 1
        $present = $false
        while (Test-Path -LiteralPath $target) {
            if (Test-SameContent $target $bytes) { $present = $true; break }
            $n++
            $target = "$base-$n"
        }
        if ($present) { continue }
        if ($DryRun) {
            Say-Plan ((M 'would copy {0} to {1} (readable only by you; the original next to .env is kept)' '{0}, {1} olarak kopyalan\u0131rd\u0131 (yaln\u0131z siz okuyabilirsiniz; .env yan\u0131ndaki as\u0131l dosya korunur)') -f $item.FullName, $target)
            continue
        }
        Initialize-EnvBackupDir
        Write-PrivateBytes -Path $target -Bytes $bytes
        Say ((M '  Copied {0} to {1} (readable only by you; the original next to .env is kept).' '  {0}, {1} olarak kopyaland\u0131 (yaln\u0131z siz okuyabilirsiniz; .env yan\u0131ndaki as\u0131l dosya korunur).') -f $item.FullName, $target)
    }
}

function Get-EnvBackupCount {
    # .env copies of this checkout in the backup directory.
    $dir = Get-EnvBackupDir
    if (-not (Test-Path -LiteralPath $dir -PathType Container)) { return 0 }
    $prefix = Get-EnvBackupPrefix
    return @(Get-ChildItem -LiteralPath $dir -Force -File |
            Where-Object { $_.Name.StartsWith($prefix, [System.StringComparison]::OrdinalIgnoreCase) }).Count
}

function Protect-EnvFiles {
    # .env and every .env.bak-* hold the secrets: readable only by you (content unchanged).
    $files = @(Join-Path $script:RepoDir '.env')
    $files += @(Get-ChildItem -LiteralPath $script:RepoDir -Filter '.env.bak-*' -Force -File -ErrorAction SilentlyContinue |
        ForEach-Object { $_.FullName })
    foreach ($file in $files) { Protect-SecretFile $file }
}

function Get-MissingProduction {
    # What the app (production mode, no development override) or a chosen override needs. The
    # Google values only when Google is one of HEALTHOS_SOURCES (IP-2).
    $missing = New-Object System.Collections.Generic.List[string]
    # Compose resolves explicit alternative env files and validates the effective role itself.
    if (-not ([string]$env:COMPOSE_ENV_FILES).Trim(',')) {
        foreach ($name in @('POSTGRES_APP_USER', 'POSTGRES_APP_PASSWORD')) {
            $value = [Environment]::GetEnvironmentVariable($name)
            if ($null -eq $value) { $value = Get-EnvValue $name }
            if (-not $value) {
                $missing.Add(((M '{0} is required before migration' 'G\u00f6\u00e7ten \u00f6nce {0} ayarlanmal\u0131') -f $name))
            }
        }
    }
    $files = @((Get-EnvValue 'COMPOSE_FILE') -split '[;:]')
    if ($files -notcontains 'docker-compose.dev.yml') {
        if (-not (Get-EnvValue 'APP_UI_TOKEN')) { $missing.Add(((M '{0} is empty' '{0} bo\u015f') -f 'APP_UI_TOKEN')) }
        $sources = @((Get-EnvValue 'HEALTHOS_SOURCES') -split '[,\s]+')
        if ($sources -contains 'google') {
            foreach ($name in @('GOOGLE_CLIENT_ID', 'GOOGLE_CLIENT_SECRET', 'GOOGLE_TOKEN_ENCRYPTION_KEY',
                    'GOOGLE_HEALTH_WEBHOOK_AUTHORIZATION')) {
                if (-not (Get-EnvValue $name)) { $missing.Add(((M '{0} is empty' '{0} bo\u015f') -f $name)) }
            }
            if (-not (Get-EnvValue 'GOOGLE_HEALTH_WEBHOOK_ENDPOINT_URI').StartsWith('https://')) {
                $missing.Add((M 'GOOGLE_HEALTH_WEBHOOK_ENDPOINT_URI must be https://<your webhook host>/webhooks/google-health' 'GOOGLE_HEALTH_WEBHOOK_ENDPOINT_URI https://<webhook-adresiniz>/webhooks/google-health olmal\u0131'))
            }
        }
    }
    if ($files -contains 'docker-compose.garmin.yml') {
        $key = Get-EnvValue 'GARMIN_API_KEY_HOST_FILE'
        if (-not $key -or -not (Test-Path -LiteralPath $key -PathType Leaf)) {
            if (-not ($DryRun -and $script:GarminPasted)) {
                $missing.Add(((M 'Garmin key file missing: {0}' 'Garmin anahtar dosyas\u0131 yok: {0}') -f $key))
            }
        }
    }
    # In every mode: the app refuses to start with any other value (empty means not set).
    if (@('', 'male', 'female') -notcontains (Get-ProfileSexValue)) {
        $missing.Add((M 'HEALTHOS_PROFILE_SEX must be male, female or empty' 'HEALTHOS_PROFILE_SEX male, female ya da bo\u015f olmal\u0131'))
    }
    return , $missing.ToArray()
}

# ---------------------------------------------------------------------------------------------
# Secrets outside .env: backup key, Apple receiver token

function Get-ConfigDir {
    if ((Test-IsWindowsHost) -and $env:APPDATA) { return (Join-Path $env:APPDATA 'HealthOS') }
    return (Join-Path (Join-Path $HOME '.config') 'healthos')
}

function Copy-LegacyConfig {
    # Files in the config directory under the misspelled name used up to 0.2.2 (HealtOS:
    # backup.key, backup.env) are copied to the new directory when missing there, readable only
    # by you. The old directory and its files are never moved, changed or deleted.
    $old = Get-HealthOSLegacyConfigDir
    $new = Get-ConfigDir
    if (-not (Test-Path -LiteralPath $old -PathType Container)) { return }
    foreach ($item in @(Get-ChildItem -LiteralPath $old -Force -File)) {
        $target = Join-Path $new $item.Name
        if (Test-Path -LiteralPath $target) { continue }
        if ($DryRun) {
            Say-Plan ((M 'copy {0} to {1} (readable only by you; the original is kept)' '{0}, {1} konumuna kopyalan\u0131rd\u0131 (yaln\u0131z siz okuyabilirsiniz; as\u0131l dosya korunur)') -f $item.FullName, $target)
            continue
        }
        if (-not (Test-Path -LiteralPath $new -PathType Container)) { Initialize-PrivateDirectory $new }
        Write-PrivateBytes -Path $target -Bytes ([System.IO.File]::ReadAllBytes($item.FullName))
        Say ((M '  Copied {0} to {1} (old name HealtOS; the original is kept).' '  {0}, {1} konumuna kopyaland\u0131 (eski ad HealtOS; as\u0131l dosya korunur).') -f $item.FullName, $target)
    }
}

function Get-UserHome {
    if ($env:USERPROFILE) { return $env:USERPROFILE }
    return $HOME
}

function Initialize-PrivateDirectory {
    param([string]$Path)
    if (Test-Path -LiteralPath $Path -PathType Container) { return }
    New-Item -ItemType Directory -Path $Path -Force | Out-Null
    Set-HealthOSPrivateAcl -Path $Path -Directory
}

function Write-PrivateBytes {
    # Writes a file readable only by you. The file is created empty, narrowed to your account
    # and only then filled, so its content is never readable by anyone else, not even briefly.
    # CreateNew: an existing file is never replaced; -Existing allows an earlier file at $Path
    # (the dry-run preview).
    param([string]$Path, [byte[]]$Bytes, [switch]$Existing)
    $mode = [System.IO.FileMode]::CreateNew
    if ($Existing) { $mode = [System.IO.FileMode]::OpenOrCreate }
    $stream = New-Object System.IO.FileStream($Path, $mode, [System.IO.FileAccess]::Write, [System.IO.FileShare]::None)
    $stream.Dispose()
    Set-HealthOSPrivateAcl -Path $Path
    $stream = New-Object System.IO.FileStream($Path, [System.IO.FileMode]::Truncate,
        [System.IO.FileAccess]::Write, [System.IO.FileShare]::None)
    try {
        $stream.Write($Bytes, 0, $Bytes.Length)
    } finally {
        $stream.Dispose()
    }
}

function New-PrivateFile {
    # Creates a new file readable only by you; never replaces an existing one.
    param([string]$Path, [string]$Content)
    $directory = Split-Path -Parent $Path
    if (-not (Test-Path -LiteralPath $directory -PathType Container)) { Initialize-PrivateDirectory $directory }
    Write-PrivateBytes -Path $Path -Bytes ((New-Object System.Text.UTF8Encoding($false)).GetBytes($Content))
}

function Protect-SecretFile {
    # An existing key or token file readable by others is narrowed to your account only (its
    # content is never touched).
    param([string]$Path)
    if (-not $Path -or -not (Test-Path -LiteralPath $Path -PathType Leaf)) { return }
    $problem = Get-HealthOSAclProblem $Path
    if (-not $problem) { return }
    if ($DryRun) {
        Say-Plan ((M 'would make {0} readable only by you (it is {1})' '{0} yaln\u0131z sizin okuyabilece\u011finiz hale getirilirdi (\u015fu an: {1})') -f $Path, $problem)
        return
    }
    Set-HealthOSPrivateAcl -Path $Path
    Say ((M '  {0} is now readable only by you (the content is unchanged).' '  {0} art\u0131k yaln\u0131z sizin taraf\u0131n\u0131zdan okunabilir (i\u00e7erik de\u011fi\u015fmedi).') -f $Path)
}

function Save-GarminKey {
    if (-not ($script:InstallSources -contains 'garmin')) { return }
    if (-not $script:GarminPasted) {
        Protect-SecretFile $script:GarminKey
        return
    }
    if ($DryRun) {
        Say-Plan ((M 'would save the key to {0} (readable only by you)' 'anahtar {0} dosyas\u0131na kaydedilirdi (yaln\u0131z siz okuyabilirsiniz)') -f $script:GarminKey)
        return
    }
    New-PrivateFile -Path $script:GarminKey -Content ($script:GarminPasted + "`n")
    Say ((M '  Saved the Garmin key to {0} (readable only by you).' '  Garmin anahtar\u0131 {0} dosyas\u0131na kaydedildi (yaln\u0131z siz okuyabilirsiniz).') -f $script:GarminKey)
}

function Get-AppleTokenPath {
    $current = Get-EnvValue 'APPLE_RECEIVER_TOKEN_HOST_FILE'
    if ($current) { return (Resolve-UserPath $current) }
    return (Join-Path (Join-Path (Join-Path (Get-UserHome) '.config') 'healthos') 'apple-receiver-token')
}

function Initialize-AppleToken {
    if ($script:AppleReceiverChoice -ne 'yes') { return }
    $file = Get-EnvValue 'APPLE_RECEIVER_TOKEN_HOST_FILE'
    if (-not $file) { return }
    $script:AppleTokenFile = $file
    if (Test-Path -LiteralPath $file -PathType Leaf) {
        Say ((M '  Apple receiver token file exists; kept (never rotated): {0}' '  Apple al\u0131c\u0131 belirte\u00e7 dosyas\u0131 var; korundu (yenilenmedi): {0}') -f $file)
        Protect-SecretFile $file
        return
    }
    if ($DryRun) {
        if ($NoStart) {
            Say-Plan ((M 'would create the Apple receiver token locally at {0}' 'Apple al\u0131c\u0131 belirteci yerel olarak {0} dosyas\u0131na yaz\u0131l\u0131rd\u0131') -f $file)
            return
        }
        Say-Plan ((M 'would build the app image and use healthos apple-token to create {0}' 'uygulama imaj\u0131 derlenir, healthos apple-token ile {0} olu\u015fturulurdu') -f $file)
        return
    }
    if ($NoStart) { $token = New-UrlSafeSecret } else { $token = New-AppleReceiverCredential }
    # Masked in a GitHub Actions log before any line could show it.
    Write-CiMask $token
    New-PrivateFile -Path $file -Content ($token + "`n")
    $script:AppleTokenNew = $token
    Say ((M '  Created the Apple receiver token file {0}.' '  Apple al\u0131c\u0131 belirte\u00e7 dosyas\u0131 {0} olu\u015fturuldu.') -f $file)
}

function New-AppleReceiverCredential {
    $docker = Find-Tool 'docker'
    if (-not $docker) {
        Stop-Installer 2 (M 'Docker is required to run healthos apple-token.' 'healthos apple-token i\u00e7in Docker gerekli.')
    }
    Say (M '  Preparing the app image to create the Apple receiver token.' '  Apple al\u0131c\u0131s\u0131 belirtecini olu\u015fturmak i\u00e7in uygulama imaj\u0131 haz\u0131rlan\u0131yor.')
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try { $image = [string](& $docker build --quiet $script:RepoDir) } finally { $ErrorActionPreference = $previous }
    if ($LASTEXITCODE -ne 0 -or $image -cnotmatch '^sha256:[a-f0-9]{64}$') {
        Stop-Installer 1 (M 'Could not build the app image for healthos apple-token.' 'healthos apple-token i\u00e7in uygulama imaj\u0131 derlenemedi.')
    }
    # The short-lived container has no network, host bind, or container log.
    $command = 'if healthos apple-token --file /tmp/apple-receiver-token >/dev/null; then cat /tmp/apple-receiver-token; else exit 1; fi'
    $ErrorActionPreference = 'Continue'
    try {
        $token = [string](& $docker run --network none --log-driver none --no-healthcheck `
            --read-only --tmpfs /tmp:rw,noexec,nosuid,nodev,mode=1777 --entrypoint /bin/sh --rm $image -c $command)
    } finally {
        $ErrorActionPreference = $previous
    }
    if ($LASTEXITCODE -ne 0 -or $token -cnotmatch '^[A-Za-z0-9_-]{43}$') {
        Stop-Installer 1 (M 'healthos apple-token did not produce a credential file.' 'healthos apple-token bir belirte\u00e7 dosyas\u0131 olu\u015fturmad\u0131.')
    }
    return $token
}

function Initialize-BackupKey {
    # An age identity outside the checkout and outside .env, readable only by you; never
    # overwritten.
    $script:BackupKey = Join-Path (Get-ConfigDir) 'backup.key'
    $keygen = Find-Tool 'age-keygen'
    if (Test-Path -LiteralPath $script:BackupKey -PathType Leaf) {
        Say ((M '  Existing backup key kept: {0}' '  Mevcut yedek anahtar\u0131 korundu: {0}') -f $script:BackupKey)
        Protect-SecretFile $script:BackupKey
    } elseif ($DryRun -and (Test-Path -LiteralPath (Join-Path (Get-HealthOSLegacyConfigDir) 'backup.key') -PathType Leaf)) {
        # Copy-LegacyConfig would have copied it by now.
        Say ((M '  The backup key would be copied from the old HealtOS directory and kept: {0}' '  Yedek anahtar\u0131 eski HealtOS klas\u00f6r\u00fcnden kopyalan\u0131r ve korunur: {0}') -f $script:BackupKey)
        return
    } elseif ($DryRun) {
        Say-Plan ('age-keygen -o "{0}"  ' -f $script:BackupKey + (M '(readable only by you)' '(yaln\u0131z siz okuyabilirsiniz)'))
        return
    } else {
        Initialize-PrivateDirectory (Get-ConfigDir)
        $previous = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        $global:LASTEXITCODE = 0
        try { & $keygen -o $script:BackupKey 2>$null } finally { $ErrorActionPreference = $previous }
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $script:BackupKey -PathType Leaf)) {
            Stop-Installer 1 ((M 'Could not create the backup key {0}.' 'Yedek anahtar\u0131 {0} olu\u015fturulamad\u0131.') -f $script:BackupKey)
        }
        Set-HealthOSPrivateAcl -Path $script:BackupKey
        Say ((M '  Created the backup key {0} (readable only by you).' '  Yedek anahtar\u0131 {0} olu\u015fturuldu (yaln\u0131z siz okuyabilirsiniz).') -f $script:BackupKey)
    }
    if ($keygen -and -not $DryRun) {
        $previous = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try { $script:BackupPubKey = (& $keygen -y $script:BackupKey 2>$null | Out-String).Trim() } finally { $ErrorActionPreference = $previous }
    }
}

# ---------------------------------------------------------------------------------------------
# Host jobs and start

function Invoke-ChildScript {
    param([string]$Path, [hashtable]$Parameters)
    # A script that ends without `exit` leaves $LASTEXITCODE as it was: start from 0.
    $global:LASTEXITCODE = 0
    & $Path @Parameters | Out-Host
    return $LASTEXITCODE
}

function Install-HostJobs {
    $windowsDir = Join-Path (Join-Path $script:RepoDir 'deploy') 'windows'
    Copy-LegacyConfig
    if ($script:AutostartChoice -eq 'yes') {
        Say-Step (M 'Autostart' 'Otomatik ba\u015flatma')
        $code = Invoke-ChildScript (Join-Path (Join-Path $script:RepoDir 'scripts') 'enable-docker-desktop-autostart.ps1') @{ DryRun = [bool]$DryRun }
        if ($code -ne 0) { Say-Warn (M 'Docker Desktop autostart was not configured.' 'Docker Desktop otomatik ba\u015flatmas\u0131 ayarlanamad\u0131.') }
    }
    if ($script:BackupsChoice -eq 'yes') {
        Say-Step (M 'Backup key' 'Yedek anahtar\u0131')
        Initialize-BackupKey
    }
    if ($script:BackupsChoice -eq 'yes' -or $script:UmayChoice -eq 'yes') {
        Say-Step (M 'Scheduled tasks' 'Zamanlanm\u0131\u015f g\u00f6revler')
        $parameters = @{
            Backup = ($script:BackupsChoice -eq 'yes')
            Umay = ($script:UmayChoice -eq 'yes')
            DryRun = [bool]$DryRun
            RepoDir = $script:RepoDir
        }
        $code = Invoke-ChildScript (Join-Path $windowsDir 'register-tasks.ps1') $parameters
        if ($code -ne 0) { Stop-Installer 1 (M 'Registering the scheduled tasks failed.' 'Zamanlanm\u0131\u015f g\u00f6revler kaydedilemedi.') }
    }
    if ($script:UmayChoice -eq 'yes') {
        Say-Step (M 'Umay bridge' 'Umay k\u00f6pr\u00fcs\u00fc')
        Say (M '  Privacy: your questions and the records Umay requests are sent to OpenAI.' '  Gizlilik: sorular\u0131n\u0131z ve Umay''\u0131n istedi\u011fi kay\u0131tlar OpenAI''a g\u00f6nderilir.')
        if ($DryRun) {
            Say-Plan ('uv sync --frozen --no-dev --python "{0}"' -f (Get-HealthOSBridgePython))
            Say-Plan ((M 'start the bridge now: {0}' 'k\u00f6pr\u00fc \u015fimdi ba\u015flat\u0131l\u0131r: {0}') -f (Join-Path $windowsDir 'start-umay-bridge.ps1'))
        } else {
            $uv = Find-Tool 'uv'
            Push-Location $script:RepoDir
            # Runtime dependencies only, like install.sh (the bridge needs no development tools), on a
            # Python that uv.lock has wheels for. The range goes in UV_PYTHON, not on the command
            # line: PowerShell does not quote '<' or '>', and a uv.cmd shim would hand them to
            # cmd.exe as redirections.
            $previousPython = $env:UV_PYTHON
            $env:UV_PYTHON = Get-HealthOSBridgePython
            $previous = $ErrorActionPreference
            $ErrorActionPreference = 'Continue'
            try { & $uv sync --frozen --no-dev | Out-Host } finally {
                $ErrorActionPreference = $previous
                Pop-Location
                $env:UV_PYTHON = $previousPython
            }
            if ($LASTEXITCODE -ne 0) { Say-Warn (M 'uv sync failed; the bridge task will retry at the next sign-in.' 'uv sync ba\u015far\u0131s\u0131z; k\u00f6pr\u00fc g\u00f6revi bir sonraki oturumda yeniden dener.') }
            $code = Invoke-ChildScript (Join-Path $windowsDir 'start-umay-bridge.ps1') @{}
            if ($code -ne 0) {
                Say-Warn ((M 'The bridge did not start. Its log says why: {0}. Two common causes: "codex login" is not done, or an older bridge is still running (Umay refuses it after an update; the log names the process to stop). Then run the installer again.' 'K\u00f6pr\u00fc ba\u015flamad\u0131. Nedeni g\u00fcnl\u00fckte: {0}. S\u0131k iki neden: "codex login" yap\u0131lmam\u0131\u015f ya da eski bir k\u00f6pr\u00fc h\u00e2l\u00e2 \u00e7al\u0131\u015f\u0131yor (Umay g\u00fcncellemeden sonra onu reddeder; g\u00fcnl\u00fck durdurulacak s\u00fcreci adland\u0131r\u0131r). Sonra kurulumu yeniden \u00e7al\u0131\u015ft\u0131r\u0131n.') -f (Join-Path (Get-HealthOSLogDir) 'umay-bridge.log'))
            }
        }
    }
}

function Invoke-InstallerCompose {
    param([string]$Docker, [string[]]$ComposeArguments, [string]$EnvFile)
    $savedFile = $env:COMPOSE_FILE
    $savedSeparator = $env:COMPOSE_PATH_SEPARATOR
    if ($EnvFile -and -not ([string]$env:COMPOSE_ENV_FILES).Trim(',') -and
            ($null -eq $env:COMPOSE_DISABLE_ENV_FILE -or
                $env:COMPOSE_DISABLE_ENV_FILE -cin @('0', 'f', 'F', 'false', 'False', 'FALSE'))) {
        $ComposeArguments = @('--env-file', $EnvFile) + $ComposeArguments
    }
    Push-Location $script:RepoDir
    $env:COMPOSE_FILE = $null
    $env:COMPOSE_PATH_SEPARATOR = $null
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try { & $Docker compose @ComposeArguments } finally {
        $ErrorActionPreference = $previous
        $env:COMPOSE_FILE = $savedFile
        $env:COMPOSE_PATH_SEPARATOR = $savedSeparator
        Pop-Location
    }
}

function Stop-ComposePortRead {
    Stop-Installer 1 (M 'Compose port check failed: unreadable Compose JSON or port model.' 'Compose port denetimi ba\u015far\u0131s\u0131z: Compose JSON \u00e7\u0131kt\u0131s\u0131 ya da port modeli okunamad\u0131.')
}

function Get-ComposeJsonScope {
    param([hashtable]$Parent)
    if (-not $Parent) { return 'project' }
    switch ($Parent.Scope) {
        'project' {
            if ($Parent.Member -ceq 'services') { return 'services' }
            if ($Parent.Member -ceq 'networks') { return 'networks' }
        }
        'services' { return 'service' }
        'service' { if ($Parent.Member -ceq 'ports') { return 'ports' } }
        'ports' { return 'port' }
        'networks' { return 'network' }
    }
}

function Get-ComposeReadableJson {
    param([string]$Model)
    # ConvertFrom-Json checks the document structure but loses duplicate keys. Scan its
    # original tokens too: \G prevents skipping input and a quoted string is a single token.
    # Returns $null for a rejected model, otherwise the model to give ConvertFrom-Json.
    # ConvertFrom-Json (Windows PowerShell 5.1 and PowerShell 7 without -AsHashtable, which
    # 5.1 lacks) refuses keys that differ only in case, but Compose emits them in objects
    # this check never reads, such as environment: {HTTP_PROXY, http_proxy}. Only there,
    # a key that case-insensitively repeats an earlier, different key of its object is
    # renamed to a placeholder. A string stays a string, so the JSON grammar ConvertFrom-Json
    # validates is unchanged, and keys in inspected objects are never renamed.
    $pattern = @'
(?x)\G[ \t\r\n]*(?:
    "(?<name>(?:\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4})|[^"\\\x00-\x1f])*)" (?<member>[ \t\r\n]*:)?
    | (?<container>[{}\[\]])
    | (?<comma>,) | : | true | false | null | -?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?
)
'@
    $frames = [Collections.Generic.Stack[hashtable]]::new()
    $readable = [Text.StringBuilder]::new($Model.Length)
    $copied = 0
    $placeholders = 0
    $end = 0
    $afterComma = $false
    foreach ($token in [regex]::Matches($Model, $pattern)) {
        $end = $token.Index + $token.Length
        $container = $token.Groups['container'].Value
        $frame = if ($frames.Count) { $frames.Peek() }
        if ($container -cin @('{', '[')) {
            $scope = Get-ComposeJsonScope $frame
            if (($container -eq '[') -ne ($scope -eq 'ports')) { $scope = '' }
            $frames.Push(@{
                Scope = $scope; Member = ''; Object = ($container -eq '{')
                Keys = [Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
                Folded = [Collections.Generic.Dictionary[string, string]]::new([StringComparer]::OrdinalIgnoreCase)
            })
        } elseif ($container -cin @('}', ']')) {
            if ($afterComma) { return $null }
            [void]$frames.Pop()
        } elseif ($frame -and $frame.Scope -and $frame.Scope -ne 'ports' -and $token.Groups['member'].Success) {
            $name = $token.Groups['name'].Value
            # Like the Unix check, expect literal names in inspected objects.
            if ($name.Contains('\') -or -not $frame.Keys.Add($name)) { return $null }
            $frame.Member = $name
        } elseif ($frame -and -not $frame.Scope -and $frame.Object -and $token.Groups['member'].Success) {
            $name = $token.Groups['name']
            $first = $null
            if (-not $frame.Folded.TryGetValue($name.Value, [ref]$first)) {
                $frame.Folded.Add($name.Value, $name.Value)
            } elseif ($first -cne $name.Value) {
                do { $placeholder = "healthos-case-key-$placeholders"; $placeholders++ } while ($Model.IndexOf($placeholder, [StringComparison]::OrdinalIgnoreCase) -ge 0)
                [void]$readable.Append($Model, $copied, $name.Index - $copied).Append($placeholder)
                $copied = $name.Index + $name.Length
            }
        } elseif ($frame -and $token.Groups['name'].Value.Contains('\')) {
            # The awk parser treats these fields as literal Compose values.
            if (($frame.Scope -eq 'service' -and $frame.Member -ceq 'network_mode') -or
                ($frame.Scope -eq 'network' -and $frame.Member -cin @('driver', 'name')) -or
                ($frame.Scope -eq 'port' -and $frame.Member -cin @('host_ip', 'published'))) { return $null }
        }
        $afterComma = $token.Groups['comma'].Success
    }
    if ($frames.Count -ne 0 -or $Model.Substring($end) -cnotmatch '\A[ \t\r\n]*\z') { return $null }
    return $readable.Append($Model, $copied, $Model.Length - $copied).ToString()
}

function Get-ComposeProperty {
    param([pscustomobject]$Object, [string]$Name)
    $property = $Object.PSObject.Properties[$Name]
    if ($property -and $property.Name -ceq $Name) { return $property }
}

function Get-ComposeNetworkViolations {
    param([pscustomobject]$Project)
    $networks = Get-ComposeProperty $Project 'networks'
    if (-not $networks) { return }
    if ($networks.Value -isnot [pscustomobject]) { Stop-ComposePortRead }
    foreach ($network in $networks.Value.PSObject.Properties) {
        if ($network.Value -isnot [pscustomobject]) { Stop-ComposePortRead }
        if ($network.Name -ceq 'host') { "$($network.Name)`t-`tnetwork name: host" }
        $name = Get-ComposeProperty $network.Value 'name'
        $driver = Get-ComposeProperty $network.Value 'driver'
        $external = Get-ComposeProperty $network.Value 'external'
        if (($name -and $name.Value -isnot [string]) -or ($driver -and $driver.Value -isnot [string]) -or
            ($external -and $external.Value -isnot [bool])) { Stop-ComposePortRead }
        if ($name -and $name.Value -ceq 'host') { "$($network.Name)`t-`tname: host" }
        if ($driver -and $driver.Value -cne 'bridge') {
            $setting = if ($driver.Value) { $driver.Value } else { '""' }
            "$($network.Name)`t-`tdriver: $setting"
        }
        if ($external -and $external.Value) { "$($network.Name)`t-`texternal: true" }
    }
}

function Get-ComposePortViolations {
    param([string]$Model)
    if (-not $Model.TrimStart().StartsWith('{')) { Stop-ComposePortRead }
    $readable = Get-ComposeReadableJson $Model
    if ($null -eq $readable) { Stop-ComposePortRead }
    try {
        $project = ConvertFrom-Json -InputObject $readable -ErrorAction Stop
    } catch [System.ArgumentException], [System.InvalidOperationException] {
        Stop-ComposePortRead
    }
    $services = Get-ComposeProperty $project 'services'
    if (-not $services -or $services.Value -isnot [pscustomobject]) { Stop-ComposePortRead }
    $serviceNames = @($services.Value.PSObject.Properties | ForEach-Object { $_.Name })
    foreach ($service in $services.Value.PSObject.Properties) {
        if ($service.Value -isnot [pscustomobject]) { Stop-ComposePortRead }
        $mode = Get-ComposeProperty $service.Value 'network_mode'
        if ($mode) {
            if ($mode.Value -isnot [string]) { Stop-ComposePortRead }
            if ($mode.Value -cnotin @('', 'bridge', 'none') -and
                -not ($mode.Value.Length -gt 8 -and $mode.Value.StartsWith('service:', [StringComparison]::Ordinal) -and
                    $mode.Value.Substring(8) -cin $serviceNames)) {
                "$($service.Name)`t-`tnetwork_mode: $($mode.Value)"
            }
        }
        $ports = Get-ComposeProperty $service.Value 'ports'
        if (-not $ports) { continue }
        if ($ports.Value -isnot [array]) { Stop-ComposePortRead }
        foreach ($port in $ports.Value) {
            if ($port -isnot [pscustomobject]) { Stop-ComposePortRead }
            $target = Get-ComposeProperty $port 'target'
            $address = Get-ComposeProperty $port 'host_ip'
            $published = Get-ComposeProperty $port 'published'
            if (-not $target -or ($target.Value -isnot [int] -and $target.Value -isnot [long]) -or $target.Value -le 0 -or
                    ($address -and $address.Value -isnot [string]) -or
                    ($published -and ($published.Value -isnot [string] -or $published.Value -cnotmatch '\A[0-9]+(-[0-9]+)?\z'))) {
                Stop-ComposePortRead
            }
            $bindHost = '*'
            $bindPort = '*'
            if ($address -and $address.Value) { $bindHost = $address.Value }
            if ($bindHost -cin @('127.0.0.1', '::1')) { continue }
            if ($bindHost.Contains(':')) { $bindHost = "[$bindHost]" }
            if ($published) { $bindPort = $published.Value }
            "$($service.Name)`t$($target.Value)`t${bindHost}:$bindPort"
        }
    }
    Get-ComposeNetworkViolations $project
}

function Test-ComposePorts {
    param([string]$EnvFile, [switch]$Preliminary)
    $docker = Find-Tool 'docker'
    if (-not $docker) {
        if ($DryRun -or $NoStart) {
            Say-Warn (M 'Compose port check unavailable: Docker is not installed.' 'Compose port denetimi yap\u0131lamad\u0131: Docker kurulu de\u011fil.')
            return
        }
        Stop-Installer 2 (M 'Compose port check requires Docker.' 'Compose port denetimi i\u00e7in Docker gerekir.')
    }
    $model = Invoke-InstallerCompose $docker @('config', '--format', 'json') -EnvFile $EnvFile
    if ($LASTEXITCODE -ne 0) {
        Stop-Installer 1 (M 'Compose port check failed: docker compose config could not resolve the configuration.' 'Compose port denetimi ba\u015far\u0131s\u0131z: docker compose config yap\u0131land\u0131rmay\u0131 \u00e7\u00f6zemedi.')
    }
    $violations = @(Get-ComposePortViolations ($model -join "`n"))
    if ($violations.Count -eq 0) {
        if (-not $Preliminary) { Say (M 'Compose port check passed.' 'Compose port denetimi ge\u00e7ti.') Green }
        return
    }
    $settings = @(Invoke-InstallerCompose $docker @('config', '--environment') -EnvFile $EnvFile |
        Where-Object { $_ -cmatch '^COMPOSE_(FILE|PROFILES)=' })
    if ($LASTEXITCODE -ne 0) {
        Stop-Installer 1 (M 'Compose port check failed: could not read Compose file and profile settings.' 'Compose port denetimi ba\u015far\u0131s\u0131z: Compose dosya ve profil ayarlar\u0131 okunamad\u0131.')
    }
    $files = $settings -clike 'COMPOSE_FILE=*'
    $profiles = $settings -clike 'COMPOSE_PROFILES=*'
    $context = "COMPOSE_FILE=$($files -creplace '^COMPOSE_FILE='), COMPOSE_PROFILES=$($profiles -creplace '^COMPOSE_PROFILES=')"
    foreach ($violation in $violations) {
        $service, $target, $binding = $violation -split "`t", 3
        if ($target -ne '-') {
            Say-Warn ((M 'Compose service {0}, container port {1}, host binding {2} ({3}). Start the port binding with 127.0.0.1:.' 'Compose servisi {0}, konteyner portu {1}, ana makine ba\u011flamas\u0131 {2} ({3}). Port ba\u011flamas\u0131n\u0131 127.0.0.1: ile ba\u015flat\u0131n.') -f $service, $target, $binding, $context)
        } elseif ($binding -clike 'network_mode:*') {
            Say-Warn ((M 'Compose service {0} uses {1} ({2}).' 'Compose servisi {0}, {1} kullan\u0131yor ({2}).') -f $service, $binding, $context)
        } else {
            Say-Warn ((M 'Compose network {0} uses {1} ({2}).' 'Compose a\u011f\u0131 {0}, {1} kullan\u0131yor ({2}).') -f $service, $binding, $context)
        }
    }
    if (-not $AllowNonLoopbackPorts) {
        Stop-Installer 1 (M 'Compose port check blocked startup. Use -AllowNonLoopbackPorts only to accept the listed bindings or network settings explicitly.' 'Compose port denetimi ba\u015flatmay\u0131 engelledi. Listelenen ba\u011flamalar\u0131 veya a\u011f ayarlar\u0131n\u0131 bilerek kabul etmek i\u00e7in -AllowNonLoopbackPorts kullan\u0131n.')
    }
}

function Test-AppleTokenContainerNeeded {
    if ($DryRun -or $NoStart -or $script:AppleReceiverChoice -ne 'yes') { return $false }
    $tokenFile = Get-EnvValue 'APPLE_RECEIVER_TOKEN_HOST_FILE'
    return ($tokenFile -and -not (Test-Path -LiteralPath $tokenFile -PathType Leaf))
}

function Start-Stack {
    Say-Step (M 'Starting HealthOS' 'HealthOS ba\u015flat\u0131l\u0131yor')
    if ($DryRun) {
        Say-Plan ((M 'docker compose up -d --build (in {0}; COMPOSE_FILE from .env)' 'docker compose up -d --build ({0} i\u00e7inde; COMPOSE_FILE .env''den)') -f $script:RepoDir)
        Say-Plan ((M 'wait for http://127.0.0.1:{0}/health/live' 'http://127.0.0.1:{0}/health/live beklenir') -f (Get-AppPort))
        return $true
    }
    # The host owns the backup metadata directory; create it before Compose would.
    $statusDir = Get-EnvValue 'BACKUP_STATUS_HOST_DIR'
    if (-not $statusDir) { $statusDir = './backup-status' }
    $statusDir = Resolve-HealthOSPath -Path $statusDir -Base $script:RepoDir
    if (-not (Test-Path -LiteralPath $statusDir -PathType Container)) { New-Item -ItemType Directory -Path $statusDir -Force | Out-Null }
    Say (M 'The first build downloads and builds the images; this takes a few minutes.' '\u0130lk derleme imajlar\u0131 indirip olu\u015fturur; birka\u00e7 dakika s\u00fcrer.')
    if (-not (Test-DockerEngine)) { Test-ComposePorts -Preliminary }
    Test-Docker
    Test-ComposePorts
    Invoke-InstallerCompose (Find-Tool 'docker') @('up', '-d', '--build') | Out-Host
    if ($LASTEXITCODE -ne 0) {
        Stop-Installer 1 (M 'docker compose up failed. See, in the checkout: docker compose logs --tail=100 migrate (the database migration runs before the app), then docker compose logs --tail=100 app. Fix the cause and run the installer again; it is safe to repeat.' 'docker compose up ba\u015far\u0131s\u0131z. Kurulum klas\u00f6r\u00fcnde bak\u0131n: docker compose logs --tail=100 migrate (veritaban\u0131 g\u00f6\u00e7\u00fc uygulamadan \u00f6nce \u00e7al\u0131\u015f\u0131r), sonra docker compose logs --tail=100 app. Nedeni giderip kurulumu yeniden \u00e7al\u0131\u015ft\u0131r\u0131n; tekrarlamak g\u00fcvenlidir.')
    }
    $url = "http://127.0.0.1:$(Get-AppPort)/health/live"
    Say ((M 'Waiting for {0} ...' '{0} bekleniyor ...') -f $url)
    for ($i = 0; $i -lt 120; $i++) {
        try {
            $response = Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec 5
            if ($response.StatusCode -eq 200) { Say (M 'HealthOS is up.' 'HealthOS \u00e7al\u0131\u015f\u0131yor.') Green; return $true }
        } catch {
            $null = $_
        }
        Start-Sleep -Seconds 5
    }
    Stop-Installer 1 (M 'HealthOS did not answer /health/live within 10 minutes. See: docker compose ps; docker compose logs --tail=100 app' 'HealthOS 10 dakika i\u00e7inde /health/live''a yan\u0131t vermedi. Bak\u0131n: docker compose ps; docker compose logs --tail=100 app')
}

# ---------------------------------------------------------------------------------------------
# Summary

function Test-OnTerminal {
    # Secrets (UI token, a new receiver token) are printed only to an interactive console.
    try { return (-not [Console]::IsOutputRedirected) } catch { return $false }
}

function Write-CiMask {
    # GitHub Actions: hide a secret value in every later line of the job log (the workflow
    # command itself is not shown).
    param([string]$Value)
    if ($env:GITHUB_ACTIONS -eq 'true' -and $Value) { Write-Host ('::add-mask::' + $Value) }
}

function Get-EnvResultPath {
    if ($script:EnvResult) { return $script:EnvResult }
    return (Join-Path $script:RepoDir '.env')
}

function Test-DetachedCheckout {
    # True when the checkout is on a tag (detached HEAD): `git symbolic-ref -q HEAD` exits 1.
    # No git or not a git checkout (exit 128): false.
    $git = Find-Tool 'git'
    if (-not $git) { return $false }
    $code = 0
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & $git -C $script:RepoDir symbolic-ref -q HEAD 2>$null | Out-Null
        $code = $LASTEXITCODE
    } catch {
        $code = 0
    } finally {
        $ErrorActionPreference = $previous
    }
    return ($code -eq 1)
}

function Show-Summary {
    param([bool]$Started, [string[]]$Missing, [switch]$UnverifiedSource)
    $port = Get-AppPort
    $url = "http://localhost:$port"
    Say-Step (M 'Summary' '\u00d6zet')
    if ($UnverifiedSource) { Show-UnverifiedSource }
    if ($DryRun) {
        Say ((M '  Dry run finished: nothing was installed or started. Preview: {0}' '  Deneme bitti: hi\u00e7bir \u015fey kurulmad\u0131 ya da ba\u015flat\u0131lmad\u0131. \u00d6nizleme: {0}') -f $script:EnvResult)
    } elseif ($Started) {
        Say (M '  HealthOS is running.' '  HealthOS \u00e7al\u0131\u015f\u0131yor.') Green
    } elseif ($Missing.Count -gt 0) {
        Say (M '  Configured, NOT started: the values below are still missing.' '  Yap\u0131land\u0131r\u0131ld\u0131, BA\u015eLATILMADI: a\u015fa\u011f\u0131daki de\u011ferler h\u00e2l\u00e2 eksik.') Yellow
    } else {
        Say (M '  Configured (not started: -NoStart).' '  Yap\u0131land\u0131r\u0131ld\u0131 (ba\u015flat\u0131lmad\u0131: -NoStart).')
    }
    if ($Missing.Count -gt 0) {
        Say ((M '  Still missing in .env ({0} mode):' '  .env i\u00e7inde h\u00e2l\u00e2 eksik ({0} kipi):') -f $script:InstallMode)
        foreach ($item in $Missing) { Say ('    - ' + $item) }
        Say (M '    Google OAuth client: README step 3 / docs/INSTALL.md; webhook: docs/CLOUDFLARE_TUNNEL.md.' '    Google OAuth istemcisi: README 3. ad\u0131m / docs/INSTALL.md; webhook: docs/CLOUDFLARE_TUNNEL.md.')
        Say ((M '    Then: cd "{0}"; docker compose up -d --build   (or re-run this installer)' '    Sonra: cd "{0}"; docker compose up -d --build   (ya da bu kurulumu yeniden \u00e7al\u0131\u015ft\u0131r\u0131n)') -f $script:RepoDir)
    }
    Say ''
    Say ('  URL: ' + $url)
    if ($DryRun) {
        Say (M '  UI token: APP_UI_TOKEN in .env (printed once after the real run).' '  Aray\u00fcz anahtar\u0131: .env i\u00e7indeki APP_UI_TOKEN (ger\u00e7ek kurulumdan sonra bir kez yaz\u0131l\u0131r).')
    } else {
        # The token only to an interactive console; a pipe, a log file or a CI log gets where
        # to read it instead (IP-11/4).
        if (Test-OnTerminal) {
            Say ((M '  UI token: {0}' '  Aray\u00fcz anahtar\u0131: {0}') -f (Get-EnvValue 'APP_UI_TOKEN')) Green
        } else {
            Say ((M '  UI token: not printed (no terminal); it is APP_UI_TOKEN in {0}: Select-String APP_UI_TOKEN "{0}"' '  Aray\u00fcz anahtar\u0131: yazd\u0131r\u0131lmad\u0131 (terminal yok); {0} i\u00e7indeki APP_UI_TOKEN: Select-String APP_UI_TOKEN "{0}"') -f (Get-EnvResultPath))
        }
        Say (M '  Keep the token private (password manager); it is the dashboard password.' '  Anahtar\u0131 gizli tutun (parola y\u00f6neticisi); panelin parolas\u0131d\u0131r.')
    }
    if ($script:EnvBackup) { Say ((M '  Previous .env: {0}' '  \u00d6nceki .env: {0}') -f $script:EnvBackup) }
    if (-not $DryRun) {
        $count = Get-EnvBackupCount
        if ($count -gt 0) {
            Say ((M '  .env backups of this checkout: {0} in {1} (readable only by you).' '  Bu kurulumun .env yedekleri: {1} i\u00e7inde {0} dosya (yaln\u0131z siz okuyabilirsiniz).') -f $count, (Get-EnvBackupDir))
        }
        if ((Get-LegacyEnvBackupList).Count -gt 0) {
            Say (M '  The older .env.bak-* copies next to .env are kept as they are.' '  .env yan\u0131ndaki eski .env.bak-* kopyalar\u0131 oldu\u011fu gibi korunur.')
        }
    }
    Say ''
    Say (M '  Next steps:' '  Sonraki ad\u0131mlar:')
    Say ((M '  - Open the URL and sign in with the UI token. Manage: cd "{0}"; docker compose ps; docker compose logs -f app' '  - Adresi a\u00e7\u0131p aray\u00fcz anahtar\u0131yla giri\u015f yap\u0131n. Y\u00f6netim: cd "{0}"; docker compose ps; docker compose logs -f app') -f $script:RepoDir)
    $version = Get-CheckoutVersion $script:RepoDir
    if ($version -match '^[0-9]{1,9}(\.[0-9]{1,9}){2,3}$' -and -not (Test-VersionOlder $version '0.3.1.1')) {
        Say (M '  - Themes: HealthOS installs with the default theme, Nile. More themes are in the plugin store (System > Plugins > Themes).' '  - Temalar: HealthOS varsay\u0131lan Nil temas\u0131yla kurulur. Di\u011fer temalar\u0131 Sistem > Eklentiler > Temalar sekmesinde bulabilirsiniz.')
    }
    if (Test-DetachedCheckout) {
        # A release tag checkout (the default since IP-8/1): `git pull` has no branch to follow.
        Say (M '  - Update later: git fetch --tags; git checkout <new release tag, e.g. vX.Y.Z>; docker compose up -d --build. Add a source: re-run with -Sources ...' '  - G\u00fcncelleme: git fetch --tags; git checkout <yeni s\u00fcr\u00fcm etiketi, \u00f6rn. vX.Y.Z>; docker compose up -d --build. Kaynak eklemek: -Sources ... ile yeniden \u00e7al\u0131\u015ft\u0131r\u0131n')
    } else {
        Say (M '  - Update later: git pull; docker compose up -d --build. Add a source: re-run with -Sources ...' '  - G\u00fcncelleme: git pull; docker compose up -d --build. Kaynak eklemek: -Sources ... ile yeniden \u00e7al\u0131\u015ft\u0131r\u0131n')
    }
    if ($script:InstallSources -contains 'google') {
        Say ((M '  - Google: redirect URI in your OAuth client: {0}' '  - Google: OAuth istemcinizdeki y\u00f6nlendirme URI''si: {0}') -f (Get-RedirectUri))
        Say ((M '    Connect: {0}/auth/google/start, then: docker compose exec app healthos backfill' '    Ba\u011flan: {0}/auth/google/start, sonra: docker compose exec app healthos backfill') -f $url)
        Say (M '    GOOGLE_TOKEN_ENCRYPTION_KEY in .env: store it in a password manager too (a restore needs it).' '    .env i\u00e7indeki GOOGLE_TOKEN_ENCRYPTION_KEY: parola y\u00f6neticisinde de saklay\u0131n (geri y\u00fckleme ister).')
    }
    if ($script:InstallSources -contains 'garmin') {
        Say (M '  - Garmin: status: docker compose exec app healthos garmin-status; history: healthos garmin-backfill' '  - Garmin: durum: docker compose exec app healthos garmin-status; ge\u00e7mi\u015f: healthos garmin-backfill')
    }
    if ($script:InstallSources -contains 'apple') {
        Say (M '  - Apple Health: iPhone Health app > profile > Export All Health Data; upload export.zip on the System page' '  - Apple Sa\u011fl\u0131k: iPhone Sa\u011fl\u0131k > profil > T\u00fcm Sa\u011fl\u0131k Verilerini D\u0131\u015fa Aktar; export.zip''i Sistem sayfas\u0131ndan y\u00fckleyin')
        Say (M ([regex]::Unescape('    (Sistem > Apple Sa\u011fl\u0131k i\u00e7e aktar). Status: docker compose exec app healthos apple-status')) '    (Sistem > Apple Sa\u011fl\u0131k i\u00e7e aktar). Durum: docker compose exec app healthos apple-status')
    }
    if ($script:AppleReceiverChoice -eq 'yes') {
        $endpoint = Get-EnvValue 'APPLE_RECEIVER_ENDPOINT_URI'
        if ($endpoint) {
            Say ((M '    Receiver: POST {0}' '    Al\u0131c\u0131: POST {0}') -f $endpoint)
        } else {
            Say (M '    Receiver: set APPLE_RECEIVER_ENDPOINT_URI=https://<your host>/webhooks/apple-health in .env' '    Al\u0131c\u0131: .env i\u00e7inde APPLE_RECEIVER_ENDPOINT_URI=https://<adresiniz>/webhooks/apple-health ayarlay\u0131n')
        }
        if ($script:AppleTokenNew -and (Test-OnTerminal)) {
            Say (M '    Add this header to the Health Auto Export REST API automation (shown once):' '    Bu ba\u015fl\u0131\u011f\u0131 Health Auto Export REST API otomasyonuna ekleyin (bir kez g\u00f6sterilir):')
            Say ('      Authorization: Bearer ' + $script:AppleTokenNew) Green
        } else {
            Say (M '    Header: Authorization: Bearer <content of APPLE_RECEIVER_TOKEN_HOST_FILE>' '    Ba\u015fl\u0131k: Authorization: Bearer <APPLE_RECEIVER_TOKEN_HOST_FILE i\u00e7eri\u011fi>')
        }
    }
    if ($script:BackupsChoice -eq 'yes') {
        Say ((M '  - Backups: daily at 03:30 (Task Scheduler: HealthOS Backup). Run one now: powershell -ExecutionPolicy Bypass -File .\scripts\backup.ps1  Log: {0}' '  - Yedekler: her g\u00fcn 03:30''da (G\u00f6rev Zamanlay\u0131c\u0131s\u0131: HealthOS Backup). \u015eimdi bir tane: powershell -ExecutionPolicy Bypass -File .\\scripts\\backup.ps1  G\u00fcnl\u00fck: {0}') -f (Join-Path (Get-HealthOSLogDir) 'backup.log'))
        if ($script:BackupKey) {
            Say ''
            Say ((M '  !!! COPY THE BACKUP KEY OFF THIS MACHINE NOW: {0}' '  !!! YEDEK ANAHTARINI \u015e\u0130MD\u0130 BU MAK\u0130NEN\u0130N DI\u015eINA KOPYALAYIN: {0}') -f $script:BackupKey) Red
            Say (M '  !!! Without it no backup can ever be read. Store it in a password manager (with .env''s GOOGLE_TOKEN_ENCRYPTION_KEY).' '  !!! Onsuz hi\u00e7bir yedek okunamaz. Parola y\u00f6neticisinde saklay\u0131n (.env''deki GOOGLE_TOKEN_ENCRYPTION_KEY ile birlikte).') Red
            if ($script:BackupPubKey) { Say ((M '  Public key: {0}' '  A\u00e7\u0131k anahtar: {0}') -f $script:BackupPubKey) }
            Say (M '  Backups are kept forever in BACKUP_HOST_DIR (default .\backups); copy them off the machine as well.' '  Yedekler BACKUP_HOST_DIR i\u00e7inde (varsay\u0131lan .\\backups) sonsuza dek saklan\u0131r; onlar\u0131 da makine d\u0131\u015f\u0131na kopyalay\u0131n.')
        }
    }
    if ($script:AutostartChoice -eq 'yes') {
        Say (M '  - Autostart: Docker Desktop starts when you sign in and brings HealthOS back; nothing runs until someone signs in.' '  - Otomatik ba\u015flatma: Docker Desktop oturum a\u00e7\u0131l\u0131nca ba\u015flar ve HealthOS''u geri getirir; biri oturum a\u00e7madan hi\u00e7bir \u015fey \u00e7al\u0131\u015fmaz.')
    }
    if ($script:UmayChoice -eq 'yes') {
        Say ((M '  - Umay: the bridge starts at sign-in (Task Scheduler: HealthOS Umay bridge). Log: {0}' '  - Umay: k\u00f6pr\u00fc oturum a\u00e7\u0131l\u0131nca ba\u015flar (G\u00f6rev Zamanlay\u0131c\u0131s\u0131: HealthOS Umay bridge). G\u00fcnl\u00fck: {0}') -f (Join-Path (Get-HealthOSLogDir) 'umay-bridge.log'))
    }
    if ($script:Notes.Count -gt 0) {
        Say ''
        Say (M '  Notes:' '  Notlar:')
        foreach ($note in $script:Notes) { Say ('  - ' + $note) }
    }
    Say ''
    Say (M '  Guide: docs/INSTALL.md (English), docs/INSTALL.tr.md (Turkish). Re-running this installer is safe.' '  Rehber: docs/INSTALL.tr.md (T\u00fcrk\u00e7e), docs/INSTALL.md (English). Kurulumu yeniden \u00e7al\u0131\u015ft\u0131rmak g\u00fcvenlidir.')
}

# ---------------------------------------------------------------------------------------------
# Main

function Initialize-InstallerState {
    # Every script-wide value starts defined (StrictMode stops on an unset variable).
    $script:InstallLang = 'en'
    if ($Lang -and @('en', 'tr') -contains $Lang.ToLowerInvariant()) { $script:InstallLang = $Lang.ToLowerInvariant() }
    $script:Unattended = [bool]$NonInteractive
    $script:Notes = New-Object System.Collections.Generic.List[string]
    $script:InstallPlatform = ''
    $script:InstallMode = ''
    $script:InstallSources = @()
    $script:SourcesSetting = 'none'
    $script:RepoDir = ''
    $script:CheckoutCloned = $false
    $script:EnvExisted = $false
    $script:EnvLines = $null
    $script:EnvSet = New-Object System.Collections.Generic.List[string]
    $script:EnvAppendedHeader = $false
    $script:EnvResult = ''
    $script:EnvBackup = ''
    $script:GoogleId = ''
    $script:GoogleSecret = ''
    $script:GarminKey = ''
    $script:GarminPasted = ''
    $script:GarminMissingKey = ''
    $script:AppleReceiverChoice = 'no'
    $script:AppleEndpoint = ''
    $script:AppleTokenFile = ''
    $script:AppleTokenNew = ''
    $script:WebhookHost = ''
    $script:BackupsChoice = 'no'
    $script:AutostartChoice = 'no'
    $script:UmayChoice = 'no'
    $script:BackupsExplicit = $false
    $script:UmayExplicit = $false
    $script:ProfileSexChoice = 'skip'
    $script:BackupKey = ''
    $script:BackupPubKey = ''
}

function Invoke-HealthOSInstaller {
    Initialize-InstallerState
    $noTerminal = $false
    if (-not $script:Unattended) {
        try { if ([Console]::IsInputRedirected) { $script:Unattended = $true; $noTerminal = $true } } catch { $null = $_ }
    }
    Test-Arguments
    if ($Help) { Show-Usage; return 0 }
    Select-Language
    Write-Host ''
    Write-Host "HealthOS installer $HEALTHOS_INSTALLER_VERSION" -ForegroundColor Cyan
    $arch = $env:PROCESSOR_ARCHITECTURE
    if (-not $arch) { $arch = [System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture }
    Say ((M 'Detected: {0} ({1})' 'Alg\u0131lanan: {0} ({1})') -f (Get-HostLabel), $arch)
    if ($noTerminal) { Say (M 'No terminal for questions: continuing with options and defaults.' 'Soru i\u00e7in terminal yok: se\u00e7enekler ve varsay\u0131lanlarla devam ediliyor.') }
    if ($DryRun) { Say (M 'Dry run: no cloning or installation. An existing checkout can produce a private .env preview and use temporary tag verification files.' 'Deneme \u00e7al\u0131\u015fmas\u0131: klonlama ve kurulum yap\u0131lmaz. Var olan klonda \u00f6zel bir .env \u00f6nizlemesi ve ge\u00e7ici etiket do\u011frulama dosyalar\u0131 olu\u015fturulabilir.') }
    if (-not (Test-IsWindowsHost) -and -not $DryRun) {
        Stop-Installer 2 ((M 'install.ps1 installs HealthOS on Windows. On {0} use install.sh: curl -fsSL {1} | bash' 'install.ps1 HealthOS''u Windows''a kurar. {0} \u00fczerinde install.sh kullan\u0131n: curl -fsSL {1} | bash') -f (Get-HostLabel), (Get-InstallShUrl))
    }
    Select-Platform
    $script:RepoDir = Resolve-Checkout
    if (-not $script:CheckoutCloned) {
        if ($script:CheckReleaseTag) { Install-VerifiedRelease $script:RepoDir }
        else {
            Confirm-CheckoutCommit $script:RepoDir
            Confirm-CheckoutWorktree $script:RepoDir
        }
        if (-not (Test-Checkout $script:RepoDir)) {
            Stop-Installer 1 ((M '{0} is missing required HealthOS files.' '{0} i\u00e7inde HealthOS i\u00e7in gereken dosyalar eksik.') -f $script:RepoDir)
        }
        $versionNotice = Get-CheckoutVersionNotice (Get-CheckoutVersion $script:RepoDir) $HEALTHOS_INSTALLER_VERSION $script:RepoDir
        if ($versionNotice) { Say-Warn $versionNotice; Add-Note $versionNotice }
    }
    Say ((M 'Checkout: {0}' 'Kurulum klas\u00f6r\u00fc: {0}') -f $script:RepoDir)
    . (Join-Path (Join-Path (Join-Path $script:RepoDir 'deploy') 'windows') 'common.ps1')
    $script:EnvLines = $null
    Read-EnvLines
    Invoke-Preflight
    Select-Mode
    Select-Sources
    Select-SourceDetails
    Select-HostJobs
    Select-ProfileSex
    Confirm-Plan
    Test-HostJobTools
    Update-EnvSettings
    $needsTokenContainer = Test-AppleTokenContainerNeeded
    if (-not $needsTokenContainer) { Initialize-AppleToken }
    Write-EnvFile
    # GitHub Actions: masked before any later line could show the token.
    Write-CiMask (Get-EnvValue 'APP_UI_TOKEN')
    if ($needsTokenContainer) {
        Test-ComposePorts -Preliminary
        Test-Docker
        Initialize-AppleToken
    }
    Save-GarminKey
    if ($DryRun) { Test-ComposePorts -EnvFile $script:EnvResult }
    elseif ($NoStart) { Test-ComposePorts }
    $missing = Get-MissingProduction
    $started = $false
    if ($missing.Count -eq 0 -and -not $NoStart) { $started = [bool](@(Start-Stack)[-1]) }
    Install-HostJobs
    Show-Summary -Started $started -Missing $missing -UnverifiedSource:$script:UnverifiedSource
    return 0
}

function Confirm-Plan {
    if ($script:Unattended) { return }
    $sources = @($script:InstallSources) -join ','
    if (-not $sources) { $sources = 'none' }
    $modeLabel = $script:InstallMode
    if ($modeLabel -eq 'trial') { $modeLabel += (M ' (look around only: no backups, do not keep data)' ' (yaln\u0131z g\u00f6z atmak i\u00e7in: yedek yok, veri saklamay\u0131n)') }
    Say ''
    Say ((M 'Plan: platform windows, mode {0}, sources {1}, backups {2}, autostart {3}, Umay {4}, profile sex {6}; checkout {5}.' 'Plan: platform windows, kip {0}, kaynaklar {1}, yedek {2}, otomatik ba\u015flatma {3}, Umay {4}, profil cinsiyeti {6}; klas\u00f6r {5}.') -f $modeLabel, $sources, (ConvertTo-YesNoLabel $script:BackupsChoice), (ConvertTo-YesNoLabel $script:AutostartChoice), (ConvertTo-YesNoLabel $script:UmayChoice), $script:RepoDir, (Get-ProfileSexPlan))
    if ((Read-YesNo (M 'Go ahead?' 'Devam edilsin mi?') 'yes') -ne 'yes') {
        Stop-Installer 0 (M 'Nothing was changed.' 'Hi\u00e7bir \u015fey de\u011fi\u015ftirilmedi.')
    }
}

$script:BoundParameters = $PSBoundParameters
$script:InstallLang = 'en'
$HealthOSExitCode = 0
try {
    # Last value: stray output of a native command must never become the exit code.
    $HealthOSExitCode = [int](@(Invoke-HealthOSInstaller)[-1])
} catch {
    if ($_.FullyQualifiedErrorId -like 'HealthOSInstallerExit*') {
        $HealthOSExitCode = [int]$_.TargetObject
        if ($_.Exception.Message) {
            if ($HealthOSExitCode -eq 0) { Write-Host $_.Exception.Message } else { [Console]::Error.WriteLine($_.Exception.Message) }
        }
    } else {
        $HealthOSExitCode = 1
        [Console]::Error.WriteLine(((M 'Installer failed: {0}' 'Kurulum ba\u015far\u0131s\u0131z: {0}') -f $_.Exception.Message))
        [Console]::Error.WriteLine((M 'Nothing was deleted. Fix the cause and run the installer again; it is safe to repeat.' 'Hi\u00e7bir \u015fey silinmedi. Nedeni giderip kurulumu yeniden \u00e7al\u0131\u015ft\u0131r\u0131n; tekrarlamak g\u00fcvenlidir.'))
    }
}
if ($HealthOSInstallerFile) { exit $HealthOSExitCode }
# `irm | iex` ran in the caller's session: leave its error preference and strict mode as they
# were (the strict mode of an interactive session is off).
$ErrorActionPreference = $HealthOSPreviousErrorAction
Set-StrictMode -Off
$global:LASTEXITCODE = $HealthOSExitCode
