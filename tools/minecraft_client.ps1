param(
    [Parameter(Mandatory = $true)][ValidateSet('start', 'status', 'stop', 'verify-assets', 'run')][string]$Action,
    [Parameter(Mandatory = $true)][string]$Instance,
    [string]$Assets,
    [string]$Index
)
$ErrorActionPreference = 'Stop'
if ($Action -eq 'verify-assets') {
    $indexData = Get-Content -LiteralPath $Index -Raw | ConvertFrom-Json
    $sha = [System.Security.Cryptography.SHA1]::Create()
    $seen = [System.Collections.Generic.HashSet[string]]::new()
    try {
        foreach ($entry in $indexData.objects.PSObject.Properties) {
            $object = $entry.Value
            if (-not $seen.Add($object.hash)) { continue }
            $path = Join-Path $Assets ("objects\" + $object.hash.Substring(0, 2) + "\" + $object.hash)
            $stream = [System.IO.File]::OpenRead($path)
            try {
                if ($stream.Length -ne $object.size) { throw "Asset size mismatch: $path" }
                $hash = [BitConverter]::ToString($sha.ComputeHash($stream)).Replace('-', '').ToLowerInvariant()
                if ($hash -ne $object.hash) { throw "Asset SHA-1 mismatch: $path" }
            } finally { $stream.Dispose() }
        }
    } finally { $sha.Dispose() }
    @{ assetsVerified = $seen.Count } | ConvertTo-Json
    exit 0
}
$marker = Get-Content -LiteralPath (Join-Path $Instance 'instance.json') -Raw | ConvertFrom-Json
if ($marker.kind -ne 'jev-minecraft-client-v1') { throw 'Instance ownership mismatch' }
$config = Get-Content -LiteralPath (Join-Path $Instance 'launch.json') -Raw | ConvertFrom-Json
if ($config.instanceId -ne $marker.instanceId -or $config.instance -ne $Instance) { throw 'Launch ownership mismatch' }
$ownerPath = Join-Path $Instance 'process.json'
$owner = $null
$process = $null
if (Test-Path -LiteralPath $ownerPath) {
    $owner = Get-Content -LiteralPath $ownerPath -Raw | ConvertFrom-Json
    if ($owner.instanceId -ne $marker.instanceId) { throw 'Process ownership mismatch' }
    $process = Get-Process -Id $owner.pid -ErrorAction SilentlyContinue
    if ($process) {
        if ($process.StartTime.ToUniversalTime().Ticks.ToString() -ne $owner.startTicks -or $process.Path -ne $config.java) {
            throw 'Recorded PID belongs to a different process; refusing to control it'
        }
        $actual = Get-CimInstance Win32_Process -Filter "ProcessId = $($owner.pid)"
        if (-not $actual.CommandLine.Contains('@' + $config.argfile)) { throw 'Recorded process command does not match this instance' }
    }
}
if ($Action -eq 'status') {
    @{ state = $(if ($process) { 'running' } else { 'stopped' }); owner = $owner } | ConvertTo-Json -Depth 5
    exit 0
}
if ($Action -eq 'start') {
    if ($process) { throw 'This instance is already running' }
    if (-not $config.ready) { throw 'AgentCraft mod is not built; run --prepare-only again after building' }
    if (Test-Path -LiteralPath $ownerPath) { Remove-Item -LiteralPath $ownerPath }
    # No redirected handles here: otherwise the WSL caller waits for the game to exit.
    $runner = Start-Process -FilePath (Join-Path $PSHOME 'powershell.exe') -ArgumentList @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', ('"' + $PSCommandPath + '"'), '-Action', 'run', '-Instance', ('"' + $Instance + '"')) -WindowStyle Hidden -PassThru
    $deadline = (Get-Date).AddSeconds(15)
    while (-not (Test-Path -LiteralPath $ownerPath)) {
        if ($runner.HasExited -or (Get-Date) -gt $deadline) { throw 'Client runner did not record startup; no process was killed' }
        Start-Sleep -Milliseconds 100
    }
    $owner = Get-Content -LiteralPath $ownerPath -Raw | ConvertFrom-Json
    @{ state = 'started'; owner = $owner; gameLaunched = $true } | ConvertTo-Json -Depth 5
    exit 0
}
if ($Action -eq 'run') {
    if ($process) { throw 'This instance is already running' }
    if (-not $config.ready) { throw 'AgentCraft mod is not built; run --prepare-only again after building' }
    $probe = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, [int]$config.devPort)
    try { $probe.Start() } finally { $probe.Stop() }
    foreach ($property in $config.env.PSObject.Properties) {
        [Environment]::SetEnvironmentVariable($property.Name, [string]$property.Value, 'Process')
    }
    $stamp = Get-Date -Format 'yyyyMMdd-HHmmss-fff'
    $stdout = Join-Path $Instance "client-$stamp.log"
    $stderr = Join-Path $Instance "client-$stamp.err.log"
    $process = Start-Process -FilePath $config.java -ArgumentList ('"@' + $config.argfile + '"') -WorkingDirectory $Instance -WindowStyle Hidden -RedirectStandardOutput $stdout -RedirectStandardError $stderr -PassThru
    $owner = @{ instanceId = $marker.instanceId; wrapperPid = $PID; pid = $process.Id; startTicks = $process.StartTime.ToUniversalTime().Ticks.ToString(); java = $config.java; argfile = $config.argfile; devPort = $config.devPort; stdout = $stdout; stderr = $stderr }
    $owner | ConvertTo-Json | Set-Content -LiteralPath ($ownerPath + '.tmp') -Encoding UTF8
    Move-Item -LiteralPath ($ownerPath + '.tmp') -Destination $ownerPath -Force
    $process.WaitForExit()
    exit 0
}
if (-not $process) {
    @{ state = 'stopped'; owner = $owner } | ConvertTo-Json -Depth 5
    exit 0
}
$listener = @(Get-NetTCPConnection -State Listen -LocalPort $owner.devPort -ErrorAction SilentlyContinue | Where-Object { $_.LocalAddress -eq '127.0.0.1' })
if ($listener.Count -ne 1 -or $listener[0].OwningProcess -ne $process.Id) {
    throw 'The recorded process does not own its loopback DevBridge; close its game window to save and stop'
}
$socket = [System.Net.WebSockets.ClientWebSocket]::new()
$cancel = [System.Threading.CancellationTokenSource]::new(10000)
try {
    $socket.ConnectAsync([Uri]"ws://127.0.0.1:$($owner.devPort)", $cancel.Token).GetAwaiter().GetResult()
    $bytes = [System.Text.Encoding]::UTF8.GetBytes('{"id":"launcher-stop","type":"dev.quit"}')
    $segment = [ArraySegment[byte]]::new($bytes)
    $socket.SendAsync($segment, [System.Net.WebSockets.WebSocketMessageType]::Text, $true, $cancel.Token).GetAwaiter().GetResult()
    if (-not $process.WaitForExit(45000)) { throw 'Quit requested, but the recorded game has not exited; no process was killed' }
} finally {
    $socket.Dispose()
    $cancel.Dispose()
}
@{ state = 'stopped'; owner = $owner } | ConvertTo-Json -Depth 5
