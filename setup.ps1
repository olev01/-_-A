[CmdletBinding()]
param([switch]$Start)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false

function Find-Python {
    $candidates = @(
        @{ Name = 'py.exe'; Arguments = @('-3') },
        @{ Name = 'python.exe'; Arguments = @() },
        @{ Name = 'python3.exe'; Arguments = @() }
    )
    foreach ($candidate in $candidates) {
        $arguments = $candidate.Arguments
        $commands = Get-Command $candidate.Name -CommandType Application -ErrorAction SilentlyContinue
        foreach ($command in $commands) {
            try {
                & $command.Source @arguments -I -S -c 'import sys; raise SystemExit(sys.version_info < (3, 11))' 2>$null
                if ($LASTEXITCODE -eq 0) {
                    return @{ Path = $command.Source; Arguments = $arguments }
                }
            } catch {
                continue
            }
        }
    }
    throw 'Python 3.11 or later is required. Install Python and rerun this script.'
}

function Read-DeepSeekKey {
    try {
        $secureKey = Read-Host 'Enter your DeepSeek API key' -AsSecureString
    } catch {
        throw 'Set DEEPSEEK_API_KEY in your environment and rerun setup, or run setup in an interactive terminal.'
    }
    $pointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secureKey)
    try {
        return [Runtime.InteropServices.Marshal]::PtrToStringBSTR($pointer).Trim()
    } finally {
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($pointer)
        $secureKey.Dispose()
    }
}

$python = Find-Python
$envPath = Join-Path $PSScriptRoot '.env'
$templatePath = Join-Path $PSScriptRoot '.env.example'
if (-not (Test-Path -LiteralPath $envPath -PathType Leaf)) {
    if (-not (Test-Path -LiteralPath $templatePath -PathType Leaf)) {
        throw '.env.example is missing. Run setup from the complete project folder.'
    }
    [IO.File]::Copy($templatePath, $envPath)
}

$bytes = [IO.File]::ReadAllBytes($envPath)
$hasBom = $bytes.Length -ge 3 -and $bytes[0] -eq 239 -and $bytes[1] -eq 187 -and $bytes[2] -eq 191
$offset = if ($hasBom) { 3 } else { 0 }
$encoding = [Text.UTF8Encoding]::new($hasBom, $true)
$content = $encoding.GetString($bytes, $offset, $bytes.Length - $offset)
$setting = [regex]::Match($content, '(?m)^[^\S\r\n]*DEEPSEEK_API_KEY[^\S\r\n]*=(?<value>[^\r\n]*)')
$fileKey = $setting.Groups['value'].Value.Trim()
if ($fileKey.Length -ge 2 -and ($fileKey[0] -eq '"' -or $fileKey[0] -eq "'") -and $fileKey[0] -eq $fileKey[$fileKey.Length - 1]) {
    $fileKey = $fileKey.Substring(1, $fileKey.Length - 2).Trim()
}

if ([string]::IsNullOrWhiteSpace($fileKey)) {
    $newKey = ([string]$env:DEEPSEEK_API_KEY).Trim()
    if (-not $newKey) { $newKey = Read-DeepSeekKey }
    if (-not $newKey -or $newKey -match '[\s\x00-\x1F\x7F''"]') {
        throw 'Enter a non-empty DeepSeek API key as one token, without spaces or quotes.'
    }
    if ($setting.Success) {
        $value = $setting.Groups['value']
        $content = $content.Remove($value.Index, $value.Length).Insert($value.Index, $newKey)
    } else {
        $lineEnding = [regex]::Match($content, '\r\n|\n|\r')
        $separator = if ($lineEnding.Success) { $lineEnding.Value } else { [Environment]::NewLine }
        if ($content.Length -and $content -notmatch '[\r\n]$') { $content += $separator }
        $content += "DEEPSEEK_API_KEY=$newKey$separator"
    }
    $temporary = Join-Path $PSScriptRoot ([IO.Path]::GetRandomFileName())
    try {
        [IO.File]::WriteAllText($temporary, $content, $encoding)
        [IO.File]::Replace($temporary, $envPath, [NullString]::Value)
    } finally {
        if (Test-Path -LiteralPath $temporary -PathType Leaf) {
            Remove-Item -LiteralPath $temporary -Force
        }
    }
}

Write-Host 'DeepSeek configuration is ready.'
if ($Start) {
    if ([string]::IsNullOrWhiteSpace($env:DEEPSEEK_API_KEY)) {
        Remove-Item Env:DEEPSEEK_API_KEY -ErrorAction SilentlyContinue
    }
    $arguments = $python.Arguments
    & $python.Path @arguments (Join-Path $PSScriptRoot 'app.py')
    exit $LASTEXITCODE
}

$escapedScriptPath = $PSCommandPath.Replace("'", "''")
Write-Host 'To start the app, run the following command.'
Write-Host "powershell -NoProfile -ExecutionPolicy Bypass -File '$escapedScriptPath' -Start"
