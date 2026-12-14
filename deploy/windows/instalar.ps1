#Requires -RunAsAdministrator
<#
  Instala (ou atualiza) o servico do PC do upload_meta como servico do Windows, via NSSM.

    powershell -ExecutionPolicy Bypass -File deploy\windows\instalar.ps1
    powershell -ExecutionPolicy Bypass -File deploy\windows\instalar.ps1 -SemSuspensao

  - copia o codigo para C:\upload-meta (ou -Destino);
  - instala o uv e um Python 3.12 DENTRO da pasta (o servico roda como LocalSystem, sem o perfil do usuario);
  - usa o local.env que estiver ao lado deste script ou em C:\upload-meta (modelo: local.env.example);
  - roda o --teste (VPS, Google, Meta, disco) e so instala o servico se passar;
  - servico "UploadMeta": sobe no boot sem ninguem logado, reinicia sozinho se cair, log com rotacao.
    Quem o NSSM chama e o lancador.py (fica em C:\upload-meta, fora do codigo que se atualiza).
  - -SemSuspensao: impede o PC de suspender/hibernar na tomada (servico parado = nada sobe).

  Depois desta instalacao o codigo se atualiza sozinho pela VPS (README, "Atualizacao automatica"):
  rodar de novo so e preciso se mudar o lancador.py, este script ou o painel (o .exe).
  Rodar de novo tambem zera o historico da atualizacao automatica. Desinstalar: desinstalar.ps1.
#>
param(
  [string]$Destino = "C:\upload-meta",
  [string]$Servico = "UploadMeta",
  [switch]$SemSuspensao
)
$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
$Origem = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path

function Passo($texto) { Write-Host "`n== $texto" -ForegroundColor Cyan }

# Para o servico e ESPERA parar. Versao antiga do servico esperava o upload em andamento terminar
# (minutos, com video grande) e ficava em StopPending: depois de 45 s, derruba o processo. O que estava
# no meio volta sozinho para a fila da VPS.
function Parar-Servico {
  $s = Get-Service $Servico -ErrorAction SilentlyContinue
  if (-not $s -or $s.Status -eq "Stopped") { return }
  if ($s.Status -ne "StopPending") { & $nssm stop $Servico confirm | Out-Null }
  $limite = (Get-Date).AddSeconds(45)
  while ((Get-Service $Servico).Status -ne "Stopped" -and (Get-Date) -lt $limite) { Start-Sleep -Seconds 2 }
  if ((Get-Service $Servico).Status -ne "Stopped") {
    Write-Host "o servico demorou a parar; derrubando o processo"
    Get-CimInstance Win32_Process | Where-Object {
      $_.ExecutablePath -and $_.ExecutablePath.StartsWith($Destino, [StringComparison]::OrdinalIgnoreCase) -and
      $_.Name -ne "UploadMeta-Painel.exe" -and $_.ProcessId -ne $PID
    } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    $limite = (Get-Date).AddSeconds(20)
    while ((Get-Service $Servico).Status -ne "Stopped" -and (Get-Date) -lt $limite) { Start-Sleep -Seconds 1 }
  }
  $final = (Get-Service $Servico).Status
  if ($final -ne "Stopped") { throw "o servico $Servico nao parou (estado: $final); reinicie o PC e rode de novo" }
  Write-Host "ok: parado"
}

New-Item -ItemType Directory -Force $Destino, "$Destino\logs", "$Destino\bin" | Out-Null
$nssm = "$Destino\bin\nssm.exe"

Passo "NSSM"
# o pacote do PC ja traz o nssm.exe 2.24 win64 (sha256 f689ee9a...a06c97); o nssm.cc vive fora do ar
if (-not (Test-Path $nssm) -and (Test-Path "$PSScriptRoot\nssm.exe")) { Copy-Item "$PSScriptRoot\nssm.exe" $nssm }
if (-not (Test-Path $nssm)) {
  try {
    $zip = Join-Path $env:TEMP "nssm-2.24.zip"
    Invoke-WebRequest "https://nssm.cc/release/nssm-2.24.zip" -OutFile $zip -UseBasicParsing
    Expand-Archive $zip (Join-Path $env:TEMP "nssm") -Force
    Copy-Item (Join-Path $env:TEMP "nssm\nssm-2.24\win64\nssm.exe") $nssm
  } catch {
    Write-Host "nssm.cc falhou ($($_.Exception.Message)); tentando winget"
    winget install --id NSSM.NSSM -e --silent --accept-source-agreements --accept-package-agreements | Out-Null
    $achado = Get-ChildItem "$env:ProgramFiles\WinGet\Links\nssm.exe", "$env:LOCALAPPDATA\Microsoft\WinGet\Links\nssm.exe" -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $achado) { $achado = Get-Command nssm -ErrorAction SilentlyContinue }
    if (-not $achado) { throw "nao achei o nssm.exe; baixe de https://nssm.cc e coloque em $nssm" }
    Copy-Item ($achado.FullName, $achado.Source | Where-Object { $_ } | Select-Object -First 1) $nssm
  }
}
Write-Host "ok: $nssm"

if (Get-Service $Servico -ErrorAction SilentlyContinue) {
  Passo "Parando o servico para atualizar"
  Parar-Servico
}

Passo "Codigo em $Destino"
if ($Origem -ne (Resolve-Path $Destino).Path) {
  Remove-Item -Recurse -Force "$Destino\src" -ErrorAction SilentlyContinue
  Copy-Item -Recurse -Force "$Origem\src" "$Destino\src"
  foreach ($f in "pyproject.toml", "uv.lock", "README.md") { Copy-Item -Force "$Origem\$f" $Destino }
  New-Item -ItemType Directory -Force "$Destino\deploy\windows" | Out-Null
  Copy-Item -Force "$PSScriptRoot\*.ps1", "$PSScriptRoot\lancador.py", "$PSScriptRoot\local.env.example" "$Destino\deploy\windows"
}
# O lancador fica na raiz, FORA de src: a atualizacao automatica troca src\upload_meta e nunca este arquivo.
Copy-Item -Force "$PSScriptRoot\lancador.py" "$Destino\lancador.py"
# Instalacao manual comeca limpa: sem versao guardada para voltar nem lista de versoes que falharam.
Remove-Item -Recurse -Force "$Destino\atualizacao" -ErrorAction SilentlyContinue
Write-Host "ok"

Passo "uv + Python 3.12 (dentro de $Destino)"
$uv = "$Destino\bin\uv.exe"
if (-not (Test-Path $uv)) {
  $env:UV_INSTALL_DIR = "$Destino\bin"
  $env:INSTALLER_NO_MODIFY_PATH = "1"
  Invoke-RestMethod https://astral.sh/uv/install.ps1 | Invoke-Expression
}
$env:UV_PYTHON_INSTALL_DIR = "$Destino\python"
$env:UV_CACHE_DIR = "$Destino\.uv-cache"
Push-Location $Destino
try {
  & $uv sync --frozen --no-dev --python 3.12 --python-preference only-managed
  if ($LASTEXITCODE -ne 0) { throw "uv sync falhou" }
} finally { Pop-Location }
$py = "$Destino\.venv\Scripts\python.exe"
Write-Host "ok: $py"

Passo "Configuracao (local.env)"
$envFile = "$Destino\local.env"
if (Test-Path "$PSScriptRoot\local.env") { Copy-Item -Force "$PSScriptRoot\local.env" $envFile }
if (-not (Test-Path $envFile)) {
  Copy-Item "$PSScriptRoot\local.env.example" $envFile
  Write-Warning "Preencha $envFile (tokens) e rode este script de novo."
  exit 1
}
# so Administradores e SYSTEM leem (tem tokens)
icacls $envFile /inheritance:r /grant:r "*S-1-5-32-544:F" "*S-1-5-18:F" | Out-Null
Write-Host "ok: $envFile (acesso restrito)"

Passo "Teste (VPS, Google, Meta, disco)"
& $py -m upload_meta.local --env $envFile --teste
if ($LASTEXITCODE -ne 0) { throw "o teste falhou: corrija o local.env e rode de novo" }

Passo "Servico $Servico"
if (-not (Get-Service $Servico -ErrorAction SilentlyContinue)) { & $nssm install $Servico $py | Out-Null }
& $nssm set $Servico Application $py | Out-Null
# caminho relativo ao AppDirectory ($Destino); o lancador liga o upload_meta.local e desfaz atualizacao que nao liga
& $nssm set $Servico AppParameters "lancador.py --env `"$envFile`"" | Out-Null
& $nssm set $Servico AppDirectory $Destino | Out-Null
& $nssm set $Servico DisplayName "Upload Meta (criativos para a Meta)" | Out-Null
& $nssm set $Servico Description "Baixa do Drive e sobe na biblioteca da Meta os criativos do /criativos (fila na VPS)." | Out-Null
& $nssm set $Servico Start SERVICE_DELAYED_AUTO_START | Out-Null
& $nssm set $Servico AppStdout "$Destino\logs\servico.log" | Out-Null
& $nssm set $Servico AppStderr "$Destino\logs\servico.log" | Out-Null
& $nssm set $Servico AppRotateFiles 1 | Out-Null
& $nssm set $Servico AppRotateOnline 1 | Out-Null
& $nssm set $Servico AppRotateBytes 10485760 | Out-Null
& $nssm set $Servico AppExit Default Restart | Out-Null
& $nssm set $Servico AppRestartDelay 10000 | Out-Null
& $nssm set $Servico AppStopMethodConsole 20000 | Out-Null
& $nssm set $Servico AppEnvironmentExtra "PYTHONUTF8=1" "PYTHONUNBUFFERED=1" | Out-Null
Parar-Servico  # garante: nunca ligar com a copia antiga ainda saindo
& $nssm start $Servico | Out-Null
$limite = (Get-Date).AddSeconds(30)
do { Start-Sleep -Seconds 2; $estado = (Get-Service $Servico).Status } while ($estado -ne "Running" -and (Get-Date) -lt $limite)
Write-Host "servico: $estado"
if ($estado -ne "Running") { throw "o servico nao ficou rodando; veja $Destino\logs\servico.log" }

$painelExe = Join-Path $PSScriptRoot "UploadMeta-Painel.exe"
if (Test-Path $painelExe) {
  Passo "Painel (abre com o Windows, fica na bandeja)"
  New-Item -ItemType Directory -Force "$Destino\painel" | Out-Null
  # O .exe portatil e so o lancador: a janela roda como "Upload Meta.exe", extraida no %TEMP%. Fechar so o
  # lancador deixava a janela ANTIGA aberta, e a nova, ao abrir, cedia a vez a ela (instancia unica).
  $aberto = [bool](Get-Process "UploadMeta-Painel", "Upload Meta" -ErrorAction SilentlyContinue)
  Get-Process "UploadMeta-Painel", "Upload Meta" -ErrorAction SilentlyContinue | Stop-Process -Force
  Start-Sleep -Seconds 2
  Copy-Item -Force $painelExe "$Destino\painel\UploadMeta-Painel.exe"
  $shell = New-Object -ComObject WScript.Shell
  foreach ($pasta in [Environment]::GetFolderPath("CommonStartup"), [Environment]::GetFolderPath("CommonDesktopDirectory")) {
    $atalho = $shell.CreateShortcut((Join-Path $pasta "Upload Meta.lnk"))
    $atalho.TargetPath = "$Destino\painel\UploadMeta-Painel.exe"
    $atalho.WorkingDirectory = "$Destino\painel"
    $atalho.Save()
  }
  Write-Host "ok: atalho na area de trabalho e na inicializacao"
  # Estava aberto: reabre ja com o .exe novo. Pelo explorer, para nao herdar o administrador deste PowerShell.
  if ($aberto) { Start-Process explorer.exe "$Destino\painel\UploadMeta-Painel.exe" }
}

if ($SemSuspensao) {
  Passo "Energia: sem suspensao/hibernacao na tomada"
  powercfg /change standby-timeout-ac 0
  powercfg /change hibernate-timeout-ac 0
}

Write-Host "`nPronto. Log: $Destino\logs\upload-meta.log" -ForegroundColor Green
Write-Host "Ver: Get-Content $Destino\logs\upload-meta.log -Tail 50 -Wait"
