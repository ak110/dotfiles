if ($env:WT_SESSION -and $Host.Name -eq 'ConsoleHost' -and
    -not ([Environment]::GetCommandLineArgs() -match '^[-/]noni') -and
    (([Environment]::GetCommandLineArgs() -match '^[-/]no(e|ex|exi|exit)$') -or
        -not ([Environment]::GetCommandLineArgs() -match '^[-/](?:c|f|e$|enc)')) -and
    -not [Console]::IsInputRedirected -and -not [Console]::IsOutputRedirected -and
    $function:prompt -and $function:prompt -ne ${function:global:Invoke-DotfilesMousePrompt}) {
    if ($env:OS -eq 'Windows_NT' -and -not ('Dotfiles.MouseReport' -as [type])) {
        try {
            Add-Type -ErrorAction Stop -Namespace Dotfiles -Name MouseReport -MemberDefinition @'
[DllImport("kernel32.dll")] static extern IntPtr GetStdHandle(int handle);
[DllImport("kernel32.dll")] static extern bool GetConsoleMode(IntPtr handle, out uint mode);
[DllImport("kernel32.dll")] static extern bool SetConsoleMode(IntPtr handle, uint mode);

public static void Reset(string sequence)
{
    const uint EnableVirtualTerminalInput = 0x200;
    IntPtr input = GetStdHandle(-10);
    uint mode;
    if (!GetConsoleMode(input, out mode)) return;
    // 仮想端末入力が無効だとConPTYが解除列を内部で消費するため、出力の間だけ有効にする。
    bool enable = (mode & EnableVirtualTerminalInput) == 0;
    try
    {
        if (enable && !SetConsoleMode(input, mode | EnableVirtualTerminalInput)) return;
        Console.Write(sequence);
    }
    finally
    {
        if (enable) SetConsoleMode(input, mode);
    }
}
'@
        } catch {
            return
        }
    }
    Set-Item Function:global:Invoke-DotfilesOriginalPrompt $function:prompt
    function global:Invoke-DotfilesMousePrompt {
        Invoke-DotfilesOriginalPrompt
        if (-not [Console]::IsInputRedirected -and -not [Console]::IsOutputRedirected) {
            $esc = [char]27
            $sequence = "$esc[?9l$esc[?1000l$esc[?1001l$esc[?1002l$esc[?1003l$esc[?1005l$esc[?1006l$esc[?1015l$esc[?1016l"
            if ($env:OS -eq 'Windows_NT') {
                [Dotfiles.MouseReport]::Reset($sequence)
            } else {
                [Console]::Write($sequence)
            }
        }
    }
    Set-Item Function:global:prompt ${function:Invoke-DotfilesMousePrompt}
}
