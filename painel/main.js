// Painel do PC fixo do upload_meta: a janela e o ícone da bandeja.
//
// A tela em si NÃO está aqui: é servida pelo serviço UploadMeta em http://127.0.0.1:8798/
// (src/upload_meta/painel_web, ver andamento.py). Assim ela atualiza junto com o serviço, pela
// atualização automática, e este .exe não precisa ser trocado no PC a cada mudança de tela.
// Aqui fica só: abrir essa página, mostrar `fora.html` enquanto o serviço não responde, e a bandeja.
// Fechar a janela esconde na bandeja; "Sair" fecha de verdade. Nada disso para o serviço.
const { app, BrowserWindow, Tray, Menu, nativeImage, session } = require('electron');
const http = require('http');
const path = require('path');

const PORTA = Number(process.env.UPLOAD_PAINEL_PORTA) || 8798;
const ORIGEM = `http://127.0.0.1:${PORTA}`;
const INTERVALO_MS = 1000;

let janela = null;
let bandeja = null;
let saindo = false;
let naTela = null; // 'servico' (a página do serviço) | 'fora' (fora.html)

if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  app.on('second-instance', () => mostrar());
}

function lerEstado() {
  return new Promise((resolve) => {
    const req = http.get({ host: '127.0.0.1', port: PORTA, path: '/estado', timeout: 2500 }, (res) => {
      let corpo = '';
      res.setEncoding('utf8');
      res.on('data', (c) => { corpo += c; });
      res.on('end', () => {
        try { resolve({ ok: res.statusCode === 200, estado: JSON.parse(corpo) }); } catch { resolve({ ok: false }); }
      });
    });
    req.on('timeout', () => req.destroy());
    req.on('error', () => resolve({ ok: false }));
  });
}

function mostrar() {
  if (!janela) return;
  if (janela.isMinimized()) janela.restore();
  janela.show();
  janela.focus();
}

function carregar(qual) {
  if (!janela || janela.isDestroyed() || naTela === qual) return;
  naTela = qual;
  if (qual === 'servico') janela.loadURL(`${ORIGEM}/`).catch(() => carregar('fora'));
  else janela.loadFile('fora.html').catch(() => {});
}

function criarJanela() {
  janela = new BrowserWindow({
    width: 520, height: 780, minWidth: 420, minHeight: 480,
    backgroundColor: '#0e1014', title: 'Upload Meta', autoHideMenuBar: true,
    icon: path.join(__dirname, 'icone.png'),
    webPreferences: { contextIsolation: true, nodeIntegration: false, sandbox: true },
  });
  // A janela só mostra a página do serviço deste PC (ou o fora.html): nada de sair daí nem abrir outra.
  const daqui = (url) => url.startsWith(`${ORIGEM}/`) || url.startsWith('file://');
  janela.webContents.on('will-navigate', (e, url) => { if (!daqui(url)) e.preventDefault(); });
  janela.webContents.on('will-redirect', (e, url) => { if (!daqui(url)) e.preventDefault(); });
  janela.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
  janela.webContents.on('did-fail-load', (_e, _codigo, _texto, _url, principal) => {
    if (principal && naTela === 'servico') carregar('fora');
  });
  janela.on('close', (e) => {
    if (!saindo) { e.preventDefault(); janela.hide(); }
  });
}

function criarBandeja() {
  bandeja = new Tray(nativeImage.createFromPath(path.join(__dirname, 'icone.png')).resize({ width: 16, height: 16 }));
  bandeja.setToolTip('Upload Meta');
  bandeja.setContextMenu(Menu.buildFromTemplate([
    { label: 'Abrir painel', click: mostrar },
    { type: 'separator' },
    { label: 'Sair', click: () => { saindo = true; app.quit(); } },
  ]));
  bandeja.on('click', mostrar);
}

async function laco() {
  const r = await lerEstado();
  // `ritmo` no estado = serviço que já serve a própria tela. Serviço antigo (sem ela) fica no fora.html.
  const comTela = r.ok && r.estado && r.estado.ritmo;
  if (comTela) carregar('servico');           // uma vez no ar, a própria página avisa se o serviço parar
  else if (naTela === null) carregar('fora');
  if (bandeja) {
    const n = r.ok ? (r.estado.ativos || []).length : 0;
    bandeja.setToolTip(!r.ok ? 'Upload Meta: serviço parado' : n ? `Upload Meta: ${n} em andamento` : 'Upload Meta: sem nada na fila');
  }
  setTimeout(laco, INTERVALO_MS);
}

app.whenReady().then(() => {
  Menu.setApplicationMenu(null);
  session.defaultSession.setPermissionRequestHandler((_wc, _permissao, responder) => responder(false));
  criarJanela();
  criarBandeja();
  laco();
  // Só para conferir o visual no desenvolvimento: PAINEL_PRINT=arquivo.png tira um print e sai.
  if (process.env.PAINEL_PRINT) {
    setTimeout(async () => {
      try {
        const img = await janela.webContents.capturePage();
        require('fs').writeFileSync(process.env.PAINEL_PRINT, img.toPNG());
      } catch (e) {
        console.error(`print falhou: ${e && e.message}`);
        process.exitCode = 1;
      }
      saindo = true;
      app.quit();
    }, Number(process.env.PAINEL_PRINT_MS) || 3500);
  }
});

app.on('before-quit', () => { saindo = true; });
app.on('window-all-closed', (e) => e.preventDefault());
