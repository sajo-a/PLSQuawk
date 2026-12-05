<#
Adds a "PLSQuawk" shortcut to the Desktop and the Start menu.

Double-clicking it starts the GUI with no console window and opens it in its own app window
(Edge or Chrome app mode, with its own private profile). Quit closes the window; closing the window
stops the program about 3 minutes later.

  powershell -ExecutionPolicy Bypass -File scripts\install_shortcut.ps1           # add
  powershell -ExecutionPolicy Bypass -File scripts\install_shortcut.ps1 -Remove   # remove

It changes nothing else: no registry entries, no installer, no download.
#>
param([switch]$Remove)

$root = Split-Path -Parent $PSScriptRoot
$pythonw = Join-Path $root ".venv\Scripts\pythonw.exe"
$icon = Join-Path $root "plsql_translator\gui\static\app.ico"
$name = "PLSQuawk.lnk"
$oldName = "PL-SQL Translator.lnk"          # an earlier name of the shortcut; replaced, never left beside the new one
$folders = @([Environment]::GetFolderPath("Desktop"), [Environment]::GetFolderPath("Programs"))

foreach ($dir in $folders) {
    $old = Join-Path $dir $oldName
    if (Test-Path $old) { Remove-Item $old -Confirm:$false; Write-Output "Removed the old shortcut $old" }
}

if ($Remove) {
    foreach ($dir in $folders) {
        $lnk = Join-Path $dir $name
        if (Test-Path $lnk) { Remove-Item $lnk -Confirm:$false; Write-Output "Removed $lnk" }
    }
    exit 0
}

if (-not (Test-Path $pythonw)) {
    Write-Error "The Python environment was not found at $pythonw. Set it up first (docs\USER_GUIDE.md, section 2)."
    exit 1
}

$shell = New-Object -ComObject WScript.Shell
foreach ($dir in $folders) {
    $lnk = Join-Path $dir $name
    $s = $shell.CreateShortcut($lnk)
    $s.TargetPath = $pythonw
    $s.Arguments = "-m plsql_translator.cli ui --app --idle-exit 3"
    $s.WorkingDirectory = $root
    $s.Description = "PLSQuawk - The PL/SQL to English Translator"
    if (Test-Path $icon) { $s.IconLocation = "$icon,0" }
    $s.Save()
    Write-Output "Created $lnk"
}
