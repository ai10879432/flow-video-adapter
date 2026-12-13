param(
    [string]$ExePath = "D:\TikTokAIVideoFactory\sub2api\sub2api.exe"
)

$ErrorActionPreference = "Stop"

$backupPath = "$ExePath.bak-before-flow-quota-window-20260916"
$encoding = [System.Text.Encoding]::ASCII
$bytes = [System.IO.File]::ReadAllBytes($ExePath)
$text = $encoding.GetString($bytes)

$target = 'it=x(()=>{if(c.account.platform!=="gemini")return[];if(!R.value)return[];const z=[];if(Ot.value){const We=R.value.gemini_shared_daily;return We&&z.push({key:"shared_daily",label:"1d",utilization:We.utilization,resetsAt:We.resets_at,windowStats:We.window_stats,color:"indigo"}),z}const ae=R.value.gemini_pro_daily;ae&&z.push({key:"pro_daily",label:"pro",utilization:ae.utilization,resetsAt:ae.resets_at,windowStats:ae.window_stats,color:"indigo"});const Se=R.value.gemini_flash_daily;return Se&&z.push({key:"flash_daily",label:"flash",utilization:Se.utilization,resetsAt:Se.resets_at,windowStats:Se.window_stats,color:"emerald"}),z})'
$replacement = 'it=x(()=>{const z=c.account.extra?.flow_quota_snapshot;if(z)return[{key:"flow",label:`Flow ${z.remaining}/${z.total}`,utilization:z.usage_percent,resetsAt:null,color:"indigo"}];if(c.account.platform!=="gemini"||!R.value)return[];const ae=Ot.value?[["shared_daily","1d","indigo"]]:[["pro_daily","pro","indigo"],["flash_daily","flash","emerald"]];return ae.flatMap(([Se,We,ct])=>{const et=R.value["gemini_"+Se];return et?[{key:Se,label:We,utilization:et.utilization,resetsAt:et.resets_at,windowStats:et.window_stats,color:ct}]:[]})})'

$first = $text.IndexOf($target, [System.StringComparison]::Ordinal)
if ($first -lt 0) {
    throw "Expected embedded AccountsView code was not found. No changes were made."
}
$second = $text.IndexOf($target, $first + 1, [System.StringComparison]::Ordinal)
if ($second -ge 0) {
    throw "Expected exactly one embedded AccountsView match, but found more than one. No changes were made."
}
if ($replacement.Length -gt $target.Length) {
    throw "Replacement is longer than the embedded asset region. No changes were made."
}

if (-not (Test-Path -LiteralPath $backupPath)) {
    [System.IO.File]::Copy($ExePath, $backupPath, $false)
}

$paddedReplacement = $replacement.PadRight($target.Length, ' ')
$replacementBytes = $encoding.GetBytes($paddedReplacement)
[System.Array]::Copy($replacementBytes, 0, $bytes, $first, $replacementBytes.Length)

$tempPath = "$ExePath.flow-quota.tmp"
[System.IO.File]::WriteAllBytes($tempPath, $bytes)
if ((Get-Item -LiteralPath $tempPath).Length -ne (Get-Item -LiteralPath $ExePath).Length) {
    Remove-Item -LiteralPath $tempPath -Force
    throw "Patched executable size changed unexpectedly. Original was preserved."
}

Move-Item -LiteralPath $tempPath -Destination $ExePath -Force
Write-Host "Patched Flow quota display at byte offset $first; backup: $backupPath"
