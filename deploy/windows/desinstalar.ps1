#Requires -RunAsAdministrator
<#
  Para e remove o servico do Windows. Os arquivos em C:\upload-meta ficam (apague a pasta se quiser).
  O que estiver no meio volta sozinho para a fila da VPS em 10 minutos.
#>
param(
  [string]$Destino = "C:\upload-meta",
  [string]$Servico = "UploadMeta"
)
$ErrorActionPreference = "Stop"
$nssm = "$Destino\bin\nssm.exe"
if (-not (Get-Service $Servico -ErrorAction SilentlyContinue)) { Write-Host "o servico $Servico nao existe"; exit 0 }
& $nssm stop $Servico confirm | Out-Null
$limite = (Get-Date).AddSeconds(45)
while ((Get-Service $Servico).Status -ne "Stopped" -and (Get-Date) -lt $limite) { Start-Sleep -Seconds 2 }
if ((Get-Service $Servico).Status -ne "Stopped") {
  # versao antiga do servico esperava o upload em andamento terminar: derruba
  Get-CimInstance Win32_Process | Where-Object {
    $_.ExecutablePath -and $_.ExecutablePath.StartsWith($Destino, [StringComparison]::OrdinalIgnoreCase) -and
    $_.Name -ne "UploadMeta-Painel.exe" -and $_.ProcessId -ne $PID
  } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
  Start-Sleep -Seconds 3
}
& $nssm remove $Servico confirm | Out-Null
Write-Host "servico $Servico removido"
