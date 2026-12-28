# A click in the Script Extender debug console starts a text selection ("Select BG3 Script Extender Debug Console"); Windows then
# blocks the game's console output and the launch freezes with no window (2026-12-28). Escape ends the selection.
Add-Type @"
using System; using System.Runtime.InteropServices;
public class ConsoleKey { [DllImport("user32.dll")] public static extern bool PostMessage(IntPtr h, uint m, IntPtr w, IntPtr l); }
"@
foreach ($p in (Get-Process bg3, bg3_dx11 -ErrorAction SilentlyContinue)) {
  if ($p.MainWindowTitle -like 'Select *Script Extender*') {
    [void][ConsoleKey]::PostMessage($p.MainWindowHandle, 0x100, [IntPtr]0x1B, [IntPtr]0x00010001)
    [void][ConsoleKey]::PostMessage($p.MainWindowHandle, 0x101, [IntPtr]0x1B, [IntPtr]0x00010001)
    'unfrozen'
  }
}
