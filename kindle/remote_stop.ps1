# Remote "off switch" for the Kindle dashboard, run on the laptop:
#   powershell -NoProfile -ExecutionPolicy Bypass -File kindle\remote_stop.ps1
# Revokes the plant's active Kindle device token(s). The Kindle sends nothing extra: at its next
# scheduled refresh (every 30 min 06:00-19:30 IST, 21:00, then 06:00) the server answers 403 and the
# Kindle leaves the dashboard and returns to its normal screen. To start it again later, run
# new_token.ps1 with the Kindle connected by USB, then tap "Solar Dashboard".
# The password is used for this one login only and is not saved.
param([string]$Api = "https://solar-backend-9mkn.onrender.com")
$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$c = Get-Credential -Message "Solar app login (to stop the Kindle dashboard; not saved)"
if (-not $c) { throw "Cancelled" }
$body = @{ email = $c.UserName; password = $c.GetNetworkCredential().Password } | ConvertTo-Json
$jwt = (Invoke-RestMethod "$Api/api/auth/login" -Method Post -ContentType "application/json" -Body $body).access_token
$c = $null; $body = $null
$h = @{ Authorization = "Bearer $jwt" }

$plant = @(Invoke-RestMethod "$Api/api/plants" -Headers $h)[0]
$active = @((Invoke-RestMethod "$Api/api/plants/$($plant.id)/kindle/devices" -Headers $h).items |
    Where-Object { $_.status -eq "active" })
if ($active.Count -eq 0) { Write-Host "No active Kindle tokens for '$($plant.name)': nothing to stop."; exit 0 }
foreach ($d in $active) {
    Invoke-RestMethod "$Api/api/plants/$($plant.id)/kindle/devices/$($d.id)" -Method Delete -Headers $h | Out-Null
    Write-Host "Revoked '$($d.name)' (id $($d.id), last seen $($d.last_seen_at))"
}

# When will the Kindle notice? Its next scheduled refresh, in IST.
$ist = [DateTime]::UtcNow.AddHours(5.5)
$m = $ist.Hour * 60 + $ist.Minute
if ($m -lt 360) { $n = 360 } elseif ($m -lt 1170) { $n = ([math]::Floor($m / 30) + 1) * 30 } elseif ($m -lt 1260) { $n = 1260 } else { $n = 360 }
Write-Host ("The Kindle will leave the dashboard at its next refresh, {0:D2}:{1:D2} IST." -f [math]::Floor($n / 60), ($n % 60))
Write-Host "For an immediate stop, hold the Kindle's power button for about 40 seconds."
