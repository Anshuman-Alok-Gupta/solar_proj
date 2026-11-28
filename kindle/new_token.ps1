# Creates a Kindle device token and writes it straight to the Kindle, run on the laptop with the
# Kindle connected by USB:
#   powershell -NoProfile -ExecutionPolicy Bypass -File kindle\new_token.ps1 [-Drive E:]
# Writes <Drive>\solar\config (BACKEND_URL + DEVICE_TOKEN, LF line endings) and checks the token with
# one real dashboard fetch. The token is not printed; the password is used once and not saved.
param(
    [string]$Drive = "E:",
    [string]$Api = "https://solar-backend-9mkn.onrender.com",
    [string]$Name = "Kindle PW3"
)
$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
if (-not (Test-Path "$Drive\documents")) { throw "No Kindle found at $Drive (expected a 'documents' folder)" }

$c = Get-Credential -Message "Solar app login (to create the Kindle token; not saved)"
if (-not $c) { throw "Cancelled" }
$body = @{ email = $c.UserName; password = $c.GetNetworkCredential().Password } | ConvertTo-Json
$jwt = (Invoke-RestMethod "$Api/api/auth/login" -Method Post -ContentType "application/json" -Body $body).access_token
$c = $null; $body = $null
$h = @{ Authorization = "Bearer $jwt" }

$plant = @(Invoke-RestMethod "$Api/api/plants" -Headers $h)[0]
$dev = Invoke-RestMethod "$Api/api/plants/$($plant.id)/kindle/devices" -Method Post -Headers $h `
    -ContentType "application/json" -Body (@{ name = $Name } | ConvertTo-Json)
Write-Host "Plant '$($plant.name)': device token '$($dev.name)' created (id $($dev.id))"

New-Item -ItemType Directory -Force "$Drive\solar" | Out-Null
[IO.File]::WriteAllText("$Drive\solar\config", "BACKEND_URL=$Api`nDEVICE_TOKEN=$($dev.token)`n")
Write-Host "Wrote $Drive\solar\config"

$r = Invoke-WebRequest "$Api/api/kindle/dashboard.png" -UseBasicParsing -Headers @{ "X-Device-Token" = $dev.token }
Write-Host "Token check: HTTP $($r.StatusCode), $($r.RawContentLength) bytes. Eject the Kindle and tap 'Solar Dashboard'."
