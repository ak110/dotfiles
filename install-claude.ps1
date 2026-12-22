param([switch]$BasicsOnly)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

# install-claude.ps1 - dotfiles 全体を導入できない環境へ agent-basics を導入・更新する。
#
# 会社マシンなど dotfiles 全体を導入できない環境向け。Claude Code と Codex へ agent-basics プラグインを導入・更新する。
# agent-toolkit はローカルでは dotfiles と一緒に使う前提のため、このスクリプトでは導入しない。
# そのため -BasicsOnly が必須であり、無しで呼ぶと何も変更せず終了コード2で終わる。
# 黙って agent-basics だけを入れると、agent-toolkit も更新されたと誤解するためである。
# Claude Code クラウドは install-claude-cloud.sh、claude.ai・Cowork は公開 marketplace を使う。
#
# cmd からの使い方 (Claude Code、Codex をインストールしたあとで実行する):
#   powershell -NoProfile -ExecutionPolicy Bypass -Command "& ([scriptblock]::Create((irm https://raw.githubusercontent.com/ak110/dotfiles/master/install-claude.ps1))) -BasicsOnly"

$basicsPluginId = 'agent-basics@ak110-dotfiles'
$script:codexMarketplaceReady = $false
$script:exitCodeOverride = 0
$script:utf8NoBom = New-Object System.Text.UTF8Encoding($false)
$codexHomeDir = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $HOME '.codex' }
$codexPluginCacheRoot = Join-Path $codexHomeDir 'plugins/cache/ak110-dotfiles/agent-basics'
$savedCacheRoot = Join-Path $codexHomeDir '.dotfiles-plugin-cache-saved/ak110-dotfiles/agent-basics'
$savedCacheRetry = '次回の実行が退避先から戻します。解消しない場合は退避先を変更せず、表示された内容とパスをdotfilesの作者へ報告してください。'

function Assert-Command {
    param([string]$name, [string]$productName, [string]$installUrl)
    if (-not (Get-Command $name -ErrorAction SilentlyContinue)) {
        throw "$productName ($name CLI) が見つかりません。$installUrl を参照して先にインストールしてください。"
    }
}

function Invoke-RequiredNativeCommand {
    param([string]$command, [string[]]$arguments)
    & $command @arguments
    if ($LASTEXITCODE -ne 0) {
        throw "$command の実行に失敗しました（終了コード: $LASTEXITCODE）。"
    }
}

# 失敗すると導入を続けられない Claude CLI の更新を実行する。
# 成功時は出力を抑え、失敗時は捕捉した標準出力・標準エラーの元診断、失敗したコマンド、終了コード、次の操作を例外へ含める。
function Invoke-RequiredClaudeCommand {
    param([string]$failureMessage, [string[]]$arguments)
    # Windows PowerShell 5.1では、Stopのまま標準エラーを`2>&1`で受けると最初の1行が終了エラーになり、
    # 残りの診断と終了コードを取得できない。この関数の中だけContinueへ下げて全出力を受け取る。
    $ErrorActionPreference = 'Continue'
    $output = & claude @arguments 2>&1
    $nativeExitCode = $LASTEXITCODE
    if ($nativeExitCode -eq 0) { return }
    $lines = @($output | ForEach-Object { "$_" })
    $lines += $failureMessage
    $lines += "失敗したコマンド: claude $($arguments -join ' ')（終了コード: $nativeExitCode）"
    $lines += '次の操作: 上の診断から原因を解消し、失敗したコマンドを再実行して成功を確認してから、install-claude.ps1を再実行してください。解消できない場合は、表示された診断と失敗したコマンドをdotfilesの作者へ報告してください。'
    throw ($lines -join [Environment]::NewLine)
}

function Install-AgentBasicsPlugin {
    Write-Output 'agent-basics プラグインを user scope にインストール・更新します...'
    & { $ErrorActionPreference = 'Continue'; & claude plugin marketplace add ak110/dotfiles --scope=user 2>&1 | Out-Null }
    Invoke-RequiredClaudeCommand 'Claude Codeマーケットプレイスの更新に失敗しました。' @('plugin', 'marketplace', 'update', 'ak110-dotfiles')
    & { $ErrorActionPreference = 'Continue'; & claude plugin install $basicsPluginId --scope=user 2>&1 | Out-Null }
    Invoke-RequiredClaudeCommand 'Claude Codeのagent-basicsプラグイン更新に失敗しました。' @('plugin', 'update', $basicsPluginId, '--scope=user')
}

function Get-CodexPluginState {
    param([string]$pluginId = $basicsPluginId)
    $jsonLines = & { $ErrorActionPreference = 'Continue'; & codex plugin list --json --marketplace ak110-dotfiles 2>$null }
    if ($LASTEXITCODE -ne 0) { return $null }
    try {
        $data = ($jsonLines -join "`n") | ConvertFrom-Json -ErrorAction Stop
    } catch {
        return $null
    }
    if ($null -eq $data -or $data.GetType() -ne [System.Management.Automation.PSCustomObject]) { return $null }
    $installedProperty = $data.PSObject.Properties['installed']
    if ($null -eq $installedProperty -or $installedProperty.Value -isnot [System.Array]) { return $null }
    $plugin = $null
    foreach ($item in @($installedProperty.Value)) {
        if ($null -eq $item -or $item.GetType() -ne [System.Management.Automation.PSCustomObject]) { return $null }
        $pluginIdProperty = $item.PSObject.Properties['pluginId']
        if ($null -eq $pluginIdProperty -or $pluginIdProperty.Value -isnot [string]) { return $null }
        if ($pluginIdProperty.Value -ne $pluginId) { continue }
        $versionProperty = $item.PSObject.Properties['version']
        $enabledProperty = $item.PSObject.Properties['enabled']
        if ($null -eq $versionProperty -or $versionProperty.Value -isnot [string] -or
            $null -eq $enabledProperty -or $enabledProperty.Value -isnot [bool]) {
            return $null
        }
        if ($null -eq $plugin) { $plugin = $item }
    }
    if ($null -eq $plugin) {
        return [PSCustomObject]@{ Present = $false; Version = $null; Enabled = $null }
    }
    return [PSCustomObject]@{
        Present = $true
        Version = $plugin.PSObject.Properties['version'].Value
        Enabled = $plugin.PSObject.Properties['enabled'].Value
    }
}

# 期待するバージョンはGitHubのmarketplace（ak110/dotfiles）を登録したCodexが取得したmanifestから読む。
# dotfilesのpost-applyはローカルの作業ツリーをmarketplaceとして登録し、そのバージョンを期待値にする。
# 単体インストーラーは作業ツリーを前提にできないため、配布元の違いをそのまま残す。
function Invoke-CodexMarketplaceScopeMigration {
    $application = (Get-Command codex -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
    $start = New-Object System.Diagnostics.ProcessStartInfo
    $start.FileName = $application
    $start.Arguments = 'app-server --listen stdio://'
    if ([IO.Path]::GetExtension($application) -in @('.cmd', '.bat')) {
        $start.FileName = $env:ComSpec
        $start.Arguments = '/D /S /C ""' + $application + '" app-server --listen stdio://"'
    }
    $start.UseShellExecute = $false
    $start.RedirectStandardInput = $true
    $start.RedirectStandardOutput = $true
    $start.StandardOutputEncoding = $script:utf8NoBom
    # 5.1は、コンソールの入力がUTF-8だと、起動と同時に標準入力へBOMを書く。Codexは、BOMの付いた最初の要求を読めず応答しない。 pyfltr: allow-comment
    if ([Console]::InputEncoding.GetPreamble().Length -gt 0) { [Console]::InputEncoding = $script:utf8NoBom }
    $process = [Diagnostics.Process]::Start($start)
    try {
        $process.StandardInput.WriteLine('{"id":0,"method":"initialize","params":{"clientInfo":{"name":"dotfiles-install","version":"1"}}}')
        Read-CodexMarketplaceResponse $process 0 | Out-Null
        $process.StandardInput.WriteLine('{"method":"initialized","params":{}}')
        $process.StandardInput.WriteLine('{"id":1,"method":"config/read","params":{"includeLayers":true}}')
        $settings = Read-CodexMarketplaceResponse $process 1
        $users = @($settings.layers | Where-Object { $_.name.type -eq 'user' })
        if ($users.Count -ne 1 -or $null -ne $users[0].name.profile) { throw 'marketplaceの設定元が一意な既定ユーザー設定ではない。' }
        $user = $users[0]
        $marketplaces = $user.config.PSObject.Properties['marketplaces']
        $property = if ($marketplaces) { $marketplaces.Value.PSObject.Properties['ak110-dotfiles'] } else { $null }
        if (-not $property) { throw '正規のGitHub登録が存在しない。' }
        $source = $property.Value
        if ($source.source_type -ne 'git' -or $source.source -cne 'https://github.com/ak110/dotfiles.git') {
            throw '正規のGitHub登録と設定が一致しないため、既存の登録を保持した。'
        }
        $scope = @('.claude-plugin', 'agent-toolkit', 'agent-basics')
        $previous = $source.PSObject.Properties['sparse_paths']
        if ($previous -and ($previous.Value -join '|') -ceq ($scope -join '|')) { return }
        if (@($source.PSObject.Properties | Where-Object { $_.Name -notin @('source_type', 'source') }).Count -gt 0) {
            throw '独自の参照や取得範囲を指定したmarketplaceは変更しない。'
        }
        $request = @{
            id = 2; method = 'config/value/write'; params = @{
                keyPath = 'marketplaces.ak110-dotfiles.sparse_paths'; value = $scope
                mergeStrategy = 'upsert'; expectedVersion = $user.version
            }
        } | ConvertTo-Json -Depth 5 -Compress
        $process.StandardInput.WriteLine($request)
        $outcome = Read-CodexMarketplaceResponse $process 2
        if ($outcome.status -cne 'ok') { throw 'marketplaceの更新が他の設定に上書きされた。' }
    } finally {
        $process.StandardInput.Dispose()
        if (-not $process.WaitForExit(5000)) { $process.Kill(); $process.WaitForExit() }
        $process.Dispose()
    }
}

function Read-CodexMarketplaceResponse {
    param([Diagnostics.Process]$process, [int]$id)
    $watch = [Diagnostics.Stopwatch]::StartNew()
    do {
        $remain = 20000 - [int]$watch.ElapsedMilliseconds
        if ($remain -le 0) { break }
        $line = $process.StandardOutput.ReadLineAsync()
        if (-not $line.Wait($remain) -or $null -eq $line.Result) { break }
        $reply = $line.Result | ConvertFrom-Json -ErrorAction Stop
        $key = $reply.PSObject.Properties['id']
        if (-not $key -or $key.Value -ne $id) { continue }
        if ($reply.PSObject.Properties['error']) { throw "Codex の設定照合が失敗: $($reply.error.code)" }
        return $reply.result
    } while ($true)
    throw 'Codexの設定照合の応答を20秒以内に取得できない。'
}

function Initialize-CodexMarketplace {
    if ($script:codexMarketplaceReady) { return }
    $count = 0
    $priorCount = [Environment]::GetEnvironmentVariable('GIT_CONFIG_COUNT', 'Process')
    if ($priorCount -and (-not [int]::TryParse($priorCount, [ref]$count) -or $count -lt 0 -or $count -eq [int]::MaxValue)) {
        throw 'GIT_CONFIG_COUNTが不正なため、既存のGit設定を変更しない。'
    }
    $key = "GIT_CONFIG_KEY_$count"
    $value = "GIT_CONFIG_VALUE_$count"
    $priorKey = [Environment]::GetEnvironmentVariable($key, 'Process')
    $priorValue = [Environment]::GetEnvironmentVariable($value, 'Process')
    $useLongPaths = $env:OS -eq 'Windows_NT'
    try {
        if ($useLongPaths) {
            # CodexのGit stagingに深いパスができる。Git for Windowsの判定だけを当該呼び出し中に変更する。 pyfltr: allow-comment
            [Environment]::SetEnvironmentVariable('GIT_CONFIG_COUNT', [string]($count + 1), 'Process')
            [Environment]::SetEnvironmentVariable($key, 'core.longpaths', 'Process')
            [Environment]::SetEnvironmentVariable($value, 'true', 'Process')
        }
        $ErrorActionPreference = 'Continue'
        $output = & codex plugin marketplace add ak110/dotfiles --sparse .claude-plugin --sparse agent-toolkit --sparse agent-basics --json 2>&1
        if ($LASTEXITCODE -ne 0) {
            try {
                Invoke-CodexMarketplaceScopeMigration
            } catch {
                throw (($output + @($_.Exception.Message, '診断を解消してinstall-claude.ps1を再実行してください。')) -join [Environment]::NewLine)
            }
        }
        Invoke-CodexMarketplaceUpgrade
        $script:codexMarketplaceReady = $true
    } finally {
        if ($useLongPaths) {
            [Environment]::SetEnvironmentVariable('GIT_CONFIG_COUNT', $priorCount, 'Process')
            [Environment]::SetEnvironmentVariable($key, $priorKey, 'Process')
            [Environment]::SetEnvironmentVariable($value, $priorValue, 'Process')
        }
    }
}

function Get-CodexExpectedPluginVersion {
    param([string]$pluginName = 'agent-basics')
    $jsonLines = & { $ErrorActionPreference = 'Continue'; & codex plugin marketplace list --json 2>$null }
    if ($LASTEXITCODE -ne 0) { throw 'Codexマーケットプレイス一覧を取得できません。' }
    try {
        $data = ($jsonLines -join "`n") | ConvertFrom-Json -ErrorAction Stop
    } catch {
        throw 'Codexマーケットプレイス一覧をJSONとして読み取れません。'
    }
    foreach ($marketplace in @($data.marketplaces)) {
        if ($marketplace.name -ne 'ak110-dotfiles' -or $marketplace.root -isnot [string]) { continue }
        $manifestPath = '<未解決>'
        try {
            $rootPath = (Resolve-Path -LiteralPath $marketplace.root -ErrorAction Stop).Path
            $marketplacePath = Join-Path $rootPath '.claude-plugin/marketplace.json'
            $localMarketplace = Get-Content -LiteralPath $marketplacePath -Raw -Encoding UTF8 | ConvertFrom-Json -ErrorAction Stop
            $entry = @($localMarketplace.plugins) | Where-Object { $_.name -eq $pluginName } | Select-Object -First 1
            if ($null -eq $entry -or $entry.source -isnot [string]) { throw 'invalid source' }
            $pluginRoot = (Resolve-Path -LiteralPath (Join-Path $rootPath $entry.source) -ErrorAction Stop).Path
            $separator = [IO.Path]::DirectorySeparatorChar
            $comparison = if ($separator -eq '\') { [StringComparison]::OrdinalIgnoreCase } else { [StringComparison]::Ordinal }
            if (-not $pluginRoot.StartsWith($rootPath.TrimEnd($separator) + $separator, $comparison)) {
                throw 'source outside marketplace root'
            }
            $manifestPath = Join-Path $pluginRoot '.codex-plugin/plugin.json'
            $manifest = Get-Content -LiteralPath $manifestPath -Raw -Encoding UTF8 | ConvertFrom-Json -ErrorAction Stop
        } catch {
            throw "$manifestPath からCodex pluginのversionを取得できません。"
        }
        if ($manifest.name -ne $pluginName) { throw "$manifestPath のnameが期待値と一致しません。" }
        if ($manifest.version -isnot [string]) { throw "$manifestPath のversionが文字列ではありません。" }
        return $manifest.version
    }
    throw 'ak110-dotfilesマーケットプレイスの登録先を取得できません。'
}

# 旧versionはCODEX_HOME直下の固定の退避先へ移動し、使用中や別ボリュームで移動できないキャッシュだけ複製する。
# 中断した実行が残した退避は、次回の実行がRestore-CodexPluginCacheSnapshotで戻す。
# 目標versionはCLIが置き換えるため元の場所に残して複製し、plugin addの失敗時に戻せるようにする。
# 移動できない旧versionも元の場所に残して複製し、CLIが途中まで消した場合に復元で補えるよう~copiedの印を付ける。
function Move-CodexPluginCacheSnapshot {
    param([string]$codexPluginCacheRoot, [string]$destination, [string]$targetVersion, [bool]$copyOnly = $false)
    if (-not (Test-Path -LiteralPath $codexPluginCacheRoot -PathType Container)) { return }
    New-Item -ItemType Directory -Path $destination -Force | Out-Null
    foreach ($cache in @(Get-ChildItem -LiteralPath $codexPluginCacheRoot -Directory)) {
        if ($cache.Attributes -band [IO.FileAttributes]::ReparsePoint) { continue }
        # 復元途中の複製（~restoring）など、バージョン番号でない名前は退避しない。
        if ($cache.Name.Contains('~')) { continue }
        $saved = Join-Path $destination $cache.Name
        if ($cache.Name -ne $targetVersion) {
            if (-not $copyOnly) {
                try { [IO.Directory]::Move($cache.FullName, $saved) } catch { Write-Verbose "移動できないため複製する: $($cache.FullName)" }
            }
            if (Test-Path -LiteralPath $cache.FullName) {
                New-Item -ItemType File -Path "$saved~copied" -Force | Out-Null
            }
        }
        if (Test-Path -LiteralPath $cache.FullName) {
            Copy-Item -LiteralPath $cache.FullName -Destination $saved -Recurse
        }
    }
}

# 退避したキャッシュにあって元のパスに無いファイルとディレクトリを補う。
# 元のパスに残るファイルはCLIが消せなかった使用中のファイルであり、置き換えずに残す。
# 各ファイルは隣で複製を仕上げてから名前の変更で置き、途中で止まっても欠けたファイルを元の名前で残さない。
function Complete-CodexPluginCacheFromSnapshot {
    param([string]$saved, [string]$destination)
    $savedFull = (Get-Item -LiteralPath $saved -Force).FullName
    foreach ($item in @(Get-ChildItem -LiteralPath $savedFull -Recurse -Force)) {
        $target = Join-Path $destination $item.FullName.Substring($savedFull.Length).TrimStart('\', '/')
        if ($item.PSIsContainer) {
            New-Item -ItemType Directory -Path $target -Force | Out-Null
            continue
        }
        if (Test-Path -LiteralPath $target) { continue }
        $staging = "$target~restoring"
        if (Test-Path -LiteralPath $staging) { Remove-Item -LiteralPath $staging -Force }
        Copy-Item -LiteralPath $item.FullName -Destination $staging
        Move-Item -LiteralPath $staging -Destination $target
    }
}

function Restore-CodexPluginCacheSnapshot {
    param([string]$codexPluginCacheRoot, [string]$savedRoot, [string]$installedVersion, [bool]$replaceExisting)
    if (-not (Test-Path -LiteralPath $savedRoot -PathType Container)) { return }
    foreach ($saved in @(Get-ChildItem -LiteralPath $savedRoot -Directory)) {
        $destination = Join-Path $codexPluginCacheRoot $saved.Name
        # キャッシュの置き換えに失敗した場合は印を残し、次回の実行も途中まで消えた元のパスより退避した内容を優先する。
        $replaceMarker = Join-Path $savedRoot "$($saved.Name)~replace"
        # 複製で退避した使用中のプラグインキャッシュは使用中のファイルが残って置き換えられないため、元のパスに無いファイルだけを補う。
        $copiedMarker = Join-Path $savedRoot "$($saved.Name)~copied"
        $copied = Test-Path -LiteralPath $copiedMarker
        $staging = "$destination~restoring"
        if (Test-Path -LiteralPath $staging) { Remove-Item -LiteralPath $staging -Recurse -Force }
        if (($replaceExisting -or (Test-Path -LiteralPath $replaceMarker)) -and -not $copied -and (Test-Path -LiteralPath $destination)) {
            New-Item -ItemType File -Path $replaceMarker -Force | Out-Null
            Remove-Item -LiteralPath $destination -Recurse -Force
        }
        if ($saved.Name -eq $installedVersion -or (Test-Path -LiteralPath $destination)) {
            if ($copied -and $saved.Name -ne $installedVersion) {
                Complete-CodexPluginCacheFromSnapshot $saved.FullName $destination
            }
            Remove-Item -LiteralPath $replaceMarker, $copiedMarker -Force -ErrorAction SilentlyContinue
            Remove-Item -LiteralPath $saved.FullName -Recurse -Force
            continue
        }
        New-Item -ItemType Directory -Path $codexPluginCacheRoot -Force | Out-Null
        try {
            [IO.Directory]::Move($saved.FullName, $destination)
            Remove-Item -LiteralPath $replaceMarker, $copiedMarker -Force -ErrorAction SilentlyContinue
        } catch {
            # cacheが別ボリュームへのリンクやjunctionの配下にあると移動できないため、
            # 複製を仕上げてから元のパスへ置き、その後に退避を削除する。
            Copy-Item -LiteralPath $saved.FullName -Destination $staging -Recurse
            [IO.Directory]::Move($staging, $destination)
            Remove-Item -LiteralPath $replaceMarker, $copiedMarker -Force -ErrorAction SilentlyContinue
            Remove-Item -LiteralPath $saved.FullName -Recurse -Force
        }
    }
    # プラグインキャッシュを元のパスへ戻した直後に中断すると、対応する退避の無い印だけが残る。
    Get-ChildItem -LiteralPath $savedRoot -File -Force | Where-Object { $_.Name -like '*~replace' -or $_.Name -like '*~copied' } | Remove-Item -Force
    # 退避先は名前が.で始まり、Linux・macOSのPowerShellでは隠し項目になるため-Forceで削除する。
    Remove-Item -LiteralPath $savedRoot -Force
    foreach ($parent in @((Split-Path -Parent $savedRoot), (Split-Path -Parent (Split-Path -Parent $savedRoot)))) {
        if (-not (Get-ChildItem -LiteralPath $parent -Force)) { Remove-Item -LiteralPath $parent -Force }
    }
}

function Invoke-CodexMarketplaceUpgrade {
    $restored = $false
    try {
        # marketplace upgrade は無効なプラグインのcacheも入れ替える。 pyfltr: allow-comment
        # agent-toolkitは更新しないが、導入済みの端末の起動中セッションが旧versionのパスを参照し続けるため同様に守る。
        $plugins = @('agent-basics', 'agent-toolkit') | ForEach-Object {
            [pscustomobject]@{
                Cache = Join-Path (Split-Path -Parent $codexPluginCacheRoot) $_
                Saved = Join-Path (Split-Path -Parent $savedCacheRoot) $_
            }
        }
        foreach ($p in $plugins) { Restore-CodexPluginCacheSnapshot $p.Cache $p.Saved '' $false }
        $restored = $true
        foreach ($p in $plugins) { Move-CodexPluginCacheSnapshot $p.Cache $p.Saved '' $true }
        Invoke-RequiredNativeCommand codex @('plugin', 'marketplace', 'upgrade', 'ak110-dotfiles', '--json')
    } finally {
        if ($restored) {
            foreach ($p in $plugins) {
                try {
                    Restore-CodexPluginCacheSnapshot $p.Cache $p.Saved '' $false
                } catch {
                    throw "退避先: $($p.Saved)。$($_.Exception.Message) $savedCacheRetry"
                }
            }
        }
    }
}

# 旧versionのcacheを退避して復元するのは、起動中のCodexのセッションが旧versionのskillsを参照し続けるためである。
function Install-CodexBasicsPlugin {
    Write-Output 'Codex側のagent-basics プラグインを設定します...'
    try {
        Restore-CodexPluginCacheSnapshot $codexPluginCacheRoot $savedCacheRoot '' $false
    } catch {
        throw "前回の実行が退避した旧cacheの復旧に失敗しました。退避先を保持します: $savedCacheRoot。$($_.Exception.Message) $savedCacheRetry"
    }
    Initialize-CodexMarketplace
    $beforeState = Get-CodexPluginState $basicsPluginId
    if ($null -eq $beforeState) { throw 'Codex plugin更新前の状態を確認できません。' }
    if ($beforeState.Present -and -not $beforeState.Enabled) {
        Write-Output 'Codex側のagent-basics は無効に設定されているため、更新しません。'
        return
    }
    $expectedVersion = Get-CodexExpectedPluginVersion
    try {
        Move-CodexPluginCacheSnapshot $codexPluginCacheRoot $savedCacheRoot $expectedVersion
    } catch {
        $snapshotError = $_
        try {
            Restore-CodexPluginCacheSnapshot $codexPluginCacheRoot $savedCacheRoot '' $false
        } catch {
            throw "Codex plugin更新前の旧cacheの退避と復旧に失敗しました。退避先を保持します: $savedCacheRoot。$($_.Exception.Message) $savedCacheRetry"
        }
        throw $snapshotError
    }
    try {
        Invoke-RequiredNativeCommand codex @('plugin', 'add', $basicsPluginId, '--json')
    } catch {
        $addError = $_
        try {
            Restore-CodexPluginCacheSnapshot $codexPluginCacheRoot $savedCacheRoot '' $true
        } catch {
            throw "Codex plugin addと旧cacheの復旧に失敗しました。退避先を保持します: $savedCacheRoot。$($_.Exception.Message) $savedCacheRetry"
        }
        throw $addError
    }
    try {
        $afterState = Get-CodexPluginState $basicsPluginId
        if ($null -eq $afterState -or -not $afterState.Present -or -not $afterState.Enabled -or $afterState.Version -ne $expectedVersion) {
            throw 'Codex plugin更新後の状態が期待値と一致しません。'
        }
        $skills = @(Get-ChildItem -LiteralPath (Join-Path $codexPluginCacheRoot "$expectedVersion/skills") -Directory -ErrorAction SilentlyContinue |
            Where-Object { Test-Path -LiteralPath (Join-Path $_.FullName 'SKILL.md') -PathType Leaf })
        if ($skills.Count -eq 0) { throw 'Codex plugin更新後のskills実体を確認できません。' }
    } finally {
        try {
            # 既存セッションが参照する全旧パスを関数の終了時に成立させるため、復旧は保護区間の終端で行う。
            Restore-CodexPluginCacheSnapshot $codexPluginCacheRoot $savedCacheRoot $expectedVersion $false
        } catch {
            throw "Codex plugin更新後の旧cache復旧に失敗しました。退避先を保持します: $savedCacheRoot。$($_.Exception.Message) $savedCacheRetry"
        }
    }
    Write-Output 'Codex側のagent-basics プラグインを設定しました。'
}

function Main {
    param([switch]$BasicsOnly)
    [Console]::OutputEncoding = [System.Text.Encoding]::UTF8

    if (-not $BasicsOnly) {
        [Console]::Error.WriteLine('install-claude.ps1はagent-basicsだけを導入します。-BasicsOnly を付けて実行してください。')
        [Console]::Error.WriteLine('agent-toolkitはローカルではdotfilesと一緒に導入します（docs/guide/claude-code-installation.md）。')
        $script:exitCodeOverride = 2
        return
    }
    Assert-Command claude 'Claude Code' 'https://docs.anthropic.com/ja/docs/claude-code/overview'
    Assert-Command codex 'Codex' 'https://developers.openai.com/codex/cli/'
    Install-AgentBasicsPlugin
    Install-CodexBasicsPlugin
    Write-Output 'Claude Code・Codexのagent-basics設定が完了しました。'
}

$exitCode = 0
try {
    Main -BasicsOnly:$BasicsOnly
} catch {
    $exitCode = 1
    [Console]::Error.WriteLine($_.Exception.Message)
}
if ($script:exitCodeOverride -ne 0) { $exitCode = $script:exitCodeOverride }
exit $exitCode
