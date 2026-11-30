<#
.SYNOPSIS
  Writes the NEW PR Sentinel parameters to SSM Parameter Store as SecureString under /treefleet/<NAME>.
.DESCRIPTION
  Hidden prompt per parameter; an empty answer skips it. Values are never printed or logged, and are not put on
  a command line: each goes through a short-lived temp file (aws --cli-input-json) that is overwritten and deleted.
  Existing parameters reused by Sentinel (GH_TOKEN, CURSOR_API_KEY, DEEPSEEK_API_KEY) are not touched here.
.PARAMETER Region   AWS region of the parameters (default: the CLI's configured region).
.PARAMETER Profile  AWS CLI profile (optional).
.PARAMETER Prefix   Parameter prefix (default /treefleet).
#>
[CmdletBinding()]
param(
  [string]$Region,
  [string]$Profile,
  [string]$Prefix = '/treefleet'
)
$ErrorActionPreference = 'Stop'
$Prefix = $Prefix.TrimEnd('/')

$names = @(
  'GITHUB_WEBHOOK_SECRET',
  'DISCORD_BOT_TOKEN',
  'DISCORD_CHANNEL_ID',
  'DISCORD_OWNER_ID',
  'DISCORD_GUILD_ID',
  'TYPESAFE_API_KEY',
  'NGROK_AUTHTOKEN'
)

$common = @()
if ($Region)  { $common += @('--region', $Region) }
if ($Profile) { $common += @('--profile', $Profile) }

function ConvertTo-PlainText([securestring]$secure) {
  $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
  try { [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr) }
  finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
}

$written = @(); $skipped = @(); $failed = @()
foreach ($name in $names) {
  $secure = Read-Host -Prompt "$Prefix/$name (blank to skip)" -AsSecureString
  if ($secure.Length -eq 0) { $skipped += $name; continue }

  $plain = ConvertTo-PlainText $secure
  $tmp = Join-Path ([IO.Path]::GetTempPath()) ([IO.Path]::GetRandomFileName())
  try {
    $payload = @{ Name = "$Prefix/$name"; Value = $plain; Type = 'SecureString'; Overwrite = $true } | ConvertTo-Json -Compress
    [IO.File]::WriteAllText($tmp, $payload, (New-Object Text.UTF8Encoding($false)))
    & aws ssm put-parameter --cli-input-json "file://$tmp" @common --output json *> $null
    if ($LASTEXITCODE -eq 0) { $written += $name } else { $failed += $name }
  }
  catch { $failed += $name }
  finally {
    if (Test-Path $tmp) {
      [IO.File]::WriteAllBytes($tmp, (New-Object byte[] ((Get-Item $tmp).Length)))
      Remove-Item $tmp -Force
    }
    $plain = $null; $payload = $null
  }
}

Write-Host ''
Write-Host ('Written : ' + ($(if ($written) { $written -join ', ' } else { '(none)' })))
Write-Host ('Skipped : ' + ($(if ($skipped) { $skipped -join ', ' } else { '(none)' })))
if ($failed) { Write-Host ('FAILED  : ' + ($failed -join ', ')); exit 1 }
