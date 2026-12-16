param([Parameter(Mandatory)][string]$Documents)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

# 更新処理のBypassは環境変数で子へ引き継がれ、PowerShell 7のモジュールを読んだ5.1は照会に失敗するため、両方を外して照会する。  pyfltr: allow-comment
function Get-ProfileScriptState([string]$Executable) {
    $command = Get-Command $Executable -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $command) { return 'Allowed' }
    $inherited = $env:PSExecutionPolicyPreference, $env:PSModulePath
    $env:PSExecutionPolicyPreference = $null
    $env:PSModulePath = Join-Path (Split-Path -Parent $command.Source) 'Modules'
    try {
        $output = @(& { $ErrorActionPreference = 'Continue'; & $command.Source -NoLogo -NoProfile -NonInteractive -Command '[string](Get-ExecutionPolicy)' 2>&1 })
        $lines = @($output | Where-Object { $_ -isnot [Management.Automation.ErrorRecord] })
        $policy = if ($LASTEXITCODE -eq 0 -and $lines.Count -eq 1) { "$($lines[0])".Trim() } else { '' }
        $detail = "終了コード $LASTEXITCODE、出力: $(($output | ForEach-Object { "$_" }) -join ' ')"
    } catch {
        $policy = ''
        $detail = "$_"
    } finally {
        $env:PSExecutionPolicyPreference, $env:PSModulePath = $inherited
    }
    if ($policy -in 'RemoteSigned', 'Unrestricted', 'Bypass') { return 'Allowed' }
    if ($policy -in 'Restricted', 'AllSigned') { return 'Blocked' }
    Write-Warning ("${Executable}の実行ポリシーを判別できないため、このエディションのPowerShellのプロファイルは変更しません（$detail）。" +
        "``& '$($command.Source)' -NoProfile -Command Get-ExecutionPolicy``で実行ポリシーを表示できることを確かめてから、update-dotfilesを再実行してください。")
    return 'Unknown'
}

$loader = 'if (Test-Path -LiteralPath "$env:USERPROFILE\AppData\Roaming\dotfiles\mouse_prompt.ps1") { . "$env:USERPROFILE\AppData\Roaming\dotfiles\mouse_prompt.ps1" }'
$appended = "`r`n$loader`r`n"
foreach ($edition in @{ Name = 'WindowsPowerShell'; Executable = 'powershell' }, @{ Name = 'PowerShell'; Executable = 'pwsh' }) {
    $directory = Join-Path $Documents $edition.Name
    $path = Join-Path $directory 'Microsoft.PowerShell_profile.ps1'
    $state = Get-ProfileScriptState $edition.Executable
    if ($state -eq 'Unknown') { continue }
    $encoding = [Text.UTF8Encoding]::new($false)
    $content = $null
    if ([IO.File]::Exists($path)) {
        $reader = [IO.StreamReader]::new($path, $encoding, $true)
        try {
            $content = $reader.ReadToEnd()
            $encoding = $reader.CurrentEncoding
        } finally {
            $reader.Dispose()
        }
    }
    $protected = $null -ne $content -and ($content.Contains('# SIG # Begin signature block') -or $content.Contains([char]0))
    if ($state -eq 'Blocked') {
        if ($null -eq $content -or -not $content.Contains($appended)) { continue }
        if ($protected) {
            Write-Warning ("実行ポリシーがスクリプトを許さないのに、署名付きか文字コードを判別できないプロファイルのため、追記したマウス報告解除の読み込み行を外せません: $path`n" +
                "起動時の読み込みエラーを止めるには、mouse_prompt.ps1を読み込む行を手で削除し、署名付きなら署名し直してください。")
            continue
        }
        # ユーザーの記述を文字コードによらず保つため、追記分のバイト列だけを除く（ISO-8859-1はバイトと文字が1対1）。  pyfltr: allow-comment
        $latin1 = [Text.Encoding]::GetEncoding(28591)
        $data = [IO.File]::ReadAllBytes($path)
        $pattern = $encoding.GetBytes($appended)
        $start = $latin1.GetString($data).LastIndexOf($latin1.GetString($pattern), [StringComparison]::Ordinal)
        if ($start -lt 0) { continue }
        $remaining = [byte[]]::new($data.Length - $pattern.Length)
        [Array]::Copy($data, 0, $remaining, 0, $start)
        [Array]::Copy($data, $start + $pattern.Length, $remaining, $start, $remaining.Length - $start)
        if ($remaining.Length -eq 0) {
            [IO.File]::Delete($path)
        } else {
            [IO.File]::WriteAllBytes($path, $remaining)
        }
        continue
    }
    if ($null -ne $content) {
        if (($content -split '\r?\n') -contains $loader) { continue }
        if ($protected) {
            Write-Warning ("署名付きか文字コードを判別できないプロファイルのため、マウス報告解除の読み込み行を追記できません: $path`n" +
                "マウス報告解除を有効にするには、mouse_prompt.ps1を読み込む行を手で加え、署名付きなら署名し直してください。")
            continue
        }
    }
    [void][IO.Directory]::CreateDirectory($directory)
    [IO.File]::AppendAllText($path, $appended, $encoding)
}
