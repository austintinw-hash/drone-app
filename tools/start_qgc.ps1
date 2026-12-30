# =====================================================================
#  Open QGroundControl - one copy only.
#  Called by start_sim.bat.
#
#  QGroundControl refuses to open a second time while its process lives:
#  the window can be gone (closed, or crashed) and the process still there,
#  holding the single-instance lock. Starting it again then says "a second
#  instance is already running" and nothing opens.
#
#  So: a QGC with a real window is left alone. A leftover QGC without a
#  window is closed first, and then a fresh one is started.
#
#  -Restart closes every QGC (window or not) and starts a fresh copy. The
#  Move drone button uses it because QGC 5.1.5 on Windows does not reconnect
#  to the simulator after PX4 starts again.
#
#  Exit codes: 0 opened (or already open), 1 not installed,
#              2 the old copy would not close.
# =====================================================================
param(
    [Parameter(Mandatory = $true)][string]$Exe,
    [switch]$Restart
)

$ErrorActionPreference = "Stop"
$processName = "QGroundControl"

function Get-Qgc {
    @(Get-Process -Name $processName -ErrorAction SilentlyContinue)
}

$instances = Get-Qgc
$open = @($instances | Where-Object { $_.MainWindowHandle -ne 0 })

if ($open.Count -gt 0 -and -not $Restart) {
    Write-Output "        already running"
    exit 0
}

if (-not (Test-Path -LiteralPath $Exe)) {
    Write-Output "  !! QGroundControl is not installed at:"
    Write-Output "     $Exe"
    exit 1
}

if ($instances.Count -gt 0) {
    if ($Restart) {
        Write-Output "        closing QGroundControl to reconnect"
    } else {
        Write-Output "        closing a leftover QGroundControl process"
    }
    foreach ($instance in $instances) {
        try { $instance.CloseMainWindow() | Out-Null } catch { }
    }
    Start-Sleep -Milliseconds 1500
    # A QGC that lost its MAVLink link can be slow to die, so keep asking
    # Windows to end it for up to a minute instead of giving up after 10 s.
    $closed = $false
    for ($i = 0; $i -lt 60; $i++) {
        $remaining = @(Get-Qgc)
        if ($remaining.Count -eq 0) {
            $closed = $true
            break
        }
        foreach ($instance in $remaining) {
            try {
                Stop-Process -Id $instance.Id -Force -ErrorAction SilentlyContinue
            } catch { }
        }
        Start-Sleep -Milliseconds 1000
    }
    if (-not $closed) {
        Write-Output "        !! a QGroundControl process will not close."
        Write-Output "           End it in Task Manager, then run start_sim.bat again."
        exit 2
    }
    # Let Windows release the UDP port the old copy held.
    Start-Sleep -Milliseconds 1000
}

# Start-Process leaves it running on its own, so closing this console keeps it.
Start-Process -FilePath $Exe | Out-Null
Write-Output "        started"
exit 0
