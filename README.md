<div align="center">

# 🚀 Meta Ads Creative Uploader & Automation Suite

**Pipeline de engenharia em Python para ingestão automatizada de criativos do Google Drive para a Meta Marketing API, com roteamento multi-idioma, triagem inteligente, varredura de compliance, tratamento de anúncios reprovados, subida automatizada de testes de campanha e painel desktop Electron + Web.**

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.12%2B-F59E0B?style=for-the-badge&logo=python&logoColor=white&labelColor=090806" alt="Python 3.12+" />
  <img src="https://img.shields.io/badge/Meta_Marketing_API-v23.0-D97706?style=for-the-badge&logo=meta&logoColor=white&labelColor=090806" alt="Meta API" />
  <img src="https://img.shields.io/badge/Google_Drive-OAuth_2.0-B45309?style=for-the-badge&logo=googledrive&logoColor=white&labelColor=090806" alt="Google Drive" />
  <img src="https://img.shields.io/badge/Electron_%2B_Web-Desktop_Panel-FBBF24?style=for-the-badge&logo=electron&logoColor=white&labelColor=090806" alt="Electron" />
  <img src="https://img.shields.io/badge/Supabase_%2B_SQLite-Orchestration-10B981?style=for-the-badge&logo=supabase&logoColor=white&labelColor=090806" alt="Supabase + SQLite" />
  <img src="https://img.shields.io/badge/Tests-504_Passed-10B981?style=for-the-badge&logo=pytest&logoColor=white&labelColor=090806" alt="504 Tests Passed" />
  <img src="https://img.shields.io/badge/Docker_%2B_Windows-Service_Ready-78350F?style=for-the-badge&logo=docker&logoColor=white&labelColor=090806" alt="Docker" />
</p>

</div>

---

## 🎯 O Problema Resolvido

Em operações de tráfego pago em escala internacional (múltiplos idiomas, contas de anúncio em USD e dezenas de criativos entregues diariamente), o processo manual de baixar vídeos/imagens do Google Drive, classificar idioma, evitar duplicidades, subir para a conta correta da Meta, acompanhar reprovações e montar campanhas de teste consome horas diárias e gera alto risco de erro humano.

Esta suíte automatiza **toda a esteira de mídia paga de ponta a ponta**, reduzindo o trabalho operacional manual a praticamente zero e mantendo rastreabilidade completa em SQLite + Supabase.

> **Nota de Portfólio:** Todos os identificadores de contas de anúncio, URLs de projetos Supabase, domínios de ofertas e grupos internos foram sanitizados e parametrizados via variáveis de ambiente (`.env.example`).

---

## 🏛️ Arquitetura do Pipeline

```mermaid
flowchart LR
    subgraph Input["📥 Entrada & Gatilhos"]
        WA["Mensagens / Grupos
(Links Google Drive)"]
        DRV["Google Drive API
(Download & Metadados)"]
    end

    subgraph Engine["⚙️ Motor Python 3.12 (upload_meta)"]
        LANG["Roteador de Idioma
(ESP · FRA · ING · KOR · +10)"]
        TRI["Triagem & Deduplicação
(Detecção de Corpo/Criativo)"]
        UP["Uploader Resiliente
(Vídeos Chunked & Imagens)"]
        COMP["Compliance & Reprovados
(Varredura Contínua de Ads)"]
        TST["Automação de Testes
(Campanhas & Bid/ROAS)"]
    end

    subgraph Targets["📤 Saída & Operação"]
        META["Meta Marketing API v23
(Contas Multi-Moeda)"]
        SUPA["Supabase RPCs + SQLite
(Fila, Estado & Auditoria)"]
        UI["Painel Electron + Web
(Monitoramento em Tempo Real)"]
    end

    WA --> SUPA
    SUPA --> Engine
    DRV --> LANG --> TRI --> UP --> META
    META --> COMP --> SUPA
    META --> TST --> SUPA
    Engine --> UI
```

---

## ✨ Funcionalidades Principais

| Módulo | O que faz |
|---|---|
| **🌐 Roteamento Multi-Idioma (`idioma.py`)** | Identifica automaticamente o idioma arquivo a arquivo pelo prefixo (`ESP`, `FRA`, `ING`, `KOR`, `ITA`, `HIN`, `JAP`, `ALE`, `PT`, `ARA`, `RUS`, `MAND`…) ou nome da pasta do Drive, direcionando cada criativo à conta de anúncios correta. |
| **🧠 Triagem & Deduplicação (`corpo.py`, `triagem.py`)** | Normaliza nomes de criativos ignorando prefixos, datas e editores para detectar corpos duplicados e impedir retrabalho ou conflito de nomenclatura. |
| **⚡ Upload Resiliente & Fila Rápida (`meta.py`, `fila.py`, `processador.py`)** | Upload de vídeos e imagens para a biblioteca de mídia da Meta com controle de ritmo, espera assíncrona de processamento, retry inteligente e persistência em SQLite. |
| **🛡️ Compliance & Reprovados (`compliance.py`, `anuncios.py`, `reprovados.py`)** | Varre continuamente anúncios ativos e reprovados nas contas de anúncio, cruza com o banco de criativos e dispara alertas acionáveis para o time. |
| **📈 Subida Automatizada de Testes (`tstauto.py`, `tstauto_subida.py`)** | Automatiza a criação e escalonamento de anúncios de teste e campanhas baseadas em regras de performance (vendas/ROAS) com validação de links de destino e modelos. |
| **🖥️ Modo PC + Painel Desktop (`painel/`, `painel_web/`, `local.py`)** | Aplicativo desktop em **Electron** conectado a uma API local + painel web em tempo real para acompanhar filas, velocidade de upload, status de compliance e auto-atualização. |
| **🐳 Deploy Flexível (`Dockerfile`, `deploy/`)** | Pronto para rodar como serviço Linux em VPS via Docker/Compose ou como serviço nativo no Windows (`deploy/windows/instalar.ps1`). |

---

## 🗂️ Estrutura do Repositório

```text
├── src/upload_meta/
│   ├── servico.py          # Loop principal do worker de fila e agendadores
│   ├── processador.py      # Orquestração de download (Drive) -> upload (Meta)
│   ├── meta.py             # Cliente Meta Marketing API (vídeos, imagens, ads)
│   ├── drive.py            # Cliente Google Drive OAuth2 (listagem e download)
│   ├── idioma.py           # Parser e roteador multi-idioma por arquivo/pasta
│   ├── corpo.py            # Normalização semântica do corpo de criativos
│   ├── triagem.py          # Detecção de duplicidades e regras de triagem
│   ├── compliance.py       # Auditoria de compliance e cruzamento de mídia
│   ├── reprovados.py       # Monitoramento e tratamento de anúncios reprovados
│   ├── tstauto.py          # Motor de regras para subida automatizada de testes
│   ├── tstauto_subida.py   # Execução de criação de criativos/anúncios na Meta
│   ├── local.py / api.py   # Modo PC local + API HTTP do painel
│   └── painel_web/         # Interface web em tempo real (HTML/CSS/JS)
├── painel/                 # Wrapper desktop Electron
├── deploy/                 # Manifests Docker/VPS e instalador Windows (PowerShell)
├── tests/                  # Suíte completa de testes automatizados (pytest)
├── .env.example            # Modelo completo de variáveis de ambiente
├── Dockerfile              # Imagem containerizada Python 3.12
└── pyproject.toml          # Configuração moderna do pacote (uv / hatchling)
```

---

## ⚡ Como Executar & Testar

### 1. Instalar dependências com `uv`

```bash
uv sync --group dev
```

### 2. Configurar variáveis de ambiente

```bash
cp .env.example .env
# Preencha as credenciais da Meta API, Google Drive OAuth2 e Supabase
```

### 3. Executar a suíte de testes automatizados

```bash
uv run pytest -v
```

### 4. Rodar o serviço

```bash
# Worker principal
uv run python -m upload_meta.servico

# Ou via Docker
docker build -t meta-ads-creative-uploader .
docker run --env-file .env meta-ads-creative-uploader
```

---

## 📄 Licença

Distribuído sob a licença **MIT**. Veja [`LICENSE`](./LICENSE) para mais detalhes.
