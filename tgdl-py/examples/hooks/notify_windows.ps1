# tgdl hook example: a Windows notification when a sync round brought new files (or failed).
#
# Use it for the "sync" event (it also understands the "channel" event). It needs nothing but
# Windows PowerShell 5.1, which every Windows 10 and 11 has: powershell.exe, not pwsh.exe
# (PowerShell 7 cannot show these notifications without extra modules). In config.json:
#
#   "hooks": {
#     "sync": ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
#              "-File", "examples/hooks/notify_windows.ps1"]
#   }
#
# "-ExecutionPolicy Bypass" lets this one script run without changing the policy of the
# machine. To try it without a notification, set the environment variable TGDL_NOTIFY_PRINT=1:
# the text is written to the output instead (tgdl puts it in its session log).
#
# How it is safe by construction:
# - the event is read as JSON from standard input (ConvertFrom-Json), and channel titles are
#   only ever used as data: never pasted into a command, a script block or Invoke-Expression;
# - the notification is built with the XML DOM (CreateTextNode), so a title holding "<", "&"
#   or quotes is shown as text and cannot change the notification's markup;
# - control characters and the invisible characters that reorder text are removed first.

$ErrorActionPreference = 'Stop'

function Get-Clean([object] $Value, [int] $Limit = 120) {
    # One line of visible text: control (Cc) and format (Cf: U+202E...) characters go.
    $text = ([string] $Value) -replace '[\p{Cc}\p{Cf}]', ' '
    $text = ($text -replace '\s+', ' ').Trim()
    if ($text.Length -gt $Limit) {
        $cut = $Limit - 3
        # An emoji is two UTF-16 units: half of one would make the notification's XML invalid.
        if ([char]::IsHighSurrogate($text[$cut - 1])) { $cut -= 1 }
        $text = $text.Substring(0, $cut) + '...'
    }
    return $text
}

function Get-Plural([int] $Count, [string] $Word) {
    if ($Count -eq 1) { return "1 $Word" }
    return "$Count ${Word}s"
}

# The document is ASCII-only JSON, so the console's code page cannot garble it.
$data = [Console]::In.ReadToEnd() | ConvertFrom-Json
if ($data.version -ne 1) { exit 0 }

if ($data.event -eq 'sync') {
    $totals = $data.totals
    if ($totals.downloaded -eq 0 -and $totals.failed -eq 0) { exit 0 }
    $title = 'tgdl: ' + (Get-Plural $totals.downloaded 'new file')
    $lines = @()
    foreach ($channel in $data.channels) {
        if ($channel.downloaded -gt 0) { $lines += (Get-Clean $channel.chat.title 60) + ": $($channel.downloaded)" }
    }
    if ($totals.failed -gt 0) { $lines += (Get-Plural $totals.failed 'channel') + ' failed' }
    $body = ($lines | Select-Object -First 4) -join '; '
} elseif ($data.event -eq 'channel') {
    if ($data.downloaded.count -eq 0) { exit 0 }
    $title = 'tgdl: ' + (Get-Plural $data.downloaded.count 'file') + ' downloaded'
    $body = Get-Clean $data.chat.title
} else {
    exit 0
}

if ($env:TGDL_NOTIFY_PRINT -eq '1') {
    Write-Output "$title | $body"
    exit 0
}

$null = [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
$null = [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime]
$xml = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent(
    [Windows.UI.Notifications.ToastTemplateType]::ToastText02)
$texts = $xml.GetElementsByTagName('text')
$null = $texts.Item(0).AppendChild($xml.CreateTextNode($title))
$null = $texts.Item(1).AppendChild($xml.CreateTextNode($body))
$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
# Shown under the name of Windows PowerShell (an app id every Windows has registered).
$appId = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId).Show($toast)
exit 0
