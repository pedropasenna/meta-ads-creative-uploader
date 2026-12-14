// A tela do painel. É servida pelo próprio serviço (andamento.py), então atualiza junto com ele; o app
// da bandeja (painel/) é só a janela. Lê GET /estado a cada segundo e a única coisa que muda é o ritmo
// (POST /config). Os cartões são reaproveitados por id (a barra de progresso anima em vez de piscar).
const $ = (id) => document.getElementById(id);
const nf1 = new Intl.NumberFormat('pt-BR', { maximumFractionDigits: 1, minimumFractionDigits: 1 });
const nf0 = new Intl.NumberFormat('pt-BR', { maximumFractionDigits: 0 });
const hora = new Intl.DateTimeFormat('pt-BR', { hour: '2-digit', minute: '2-digit', timeZone: 'America/Sao_Paulo' });
const diaHora = new Intl.DateTimeFormat('pt-BR', { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit', timeZone: 'America/Sao_Paulo' });
const INTERVALO_MS = 1000;
const HOSTS = { graph: 'graph.facebook.com', 'graph-video': 'graph-video.facebook.com' };

function tamanho(b) {
  if (!b) return '0 MB';
  if (b >= 1024 ** 3) return `${nf1.format(b / 1024 ** 3)} GB`;
  if (b >= 1024 ** 2) return `${nf0.format(b / 1024 ** 2)} MB`;
  return `${nf0.format(Math.max(1, b / 1024))} KB`;
}
function velocidade(bps) {
  if (!bps) return '';
  const mbs = bps / 1024 / 1024;
  return `${nf1.format(mbs)} MB/s (${nf0.format(bps * 8 / 1e6)} Mbps)`;
}
function duracao(s) {
  if (s == null) return '';
  s = Math.max(0, Math.round(s));
  if (s < 60) return `${s} s`;
  const m = Math.floor(s / 60), r = s % 60;
  if (m < 60) return r ? `${m} min ${r} s` : `${m} min`;
  return `${Math.floor(m / 60)} h ${m % 60} min`;
}
function quando(epoch) {
  if (!epoch) return '';
  const d = new Date(epoch * 1000);
  const hoje = new Date().toDateString() === d.toDateString();
  return hoje ? hora.format(d) : diaHora.format(d);
}
function tipo(j) { return j.tipo === 'video' ? 'vídeo' : j.tipo === 'imagem' ? 'imagem' : j.tipo; }
function quemPediu(j) {
  const partes = [];
  if (j.autor) partes.push(j.autor);
  if (j.pedido_em) partes.push(`pedido às ${quando(j.pedido_em)}`);
  return partes;
}

function el(tag, classe, texto) {
  const e = document.createElement(tag);
  if (classe) e.className = classe;
  if (texto != null) e.textContent = texto;
  return e;
}

// --- arquivos em andamento e concluídos ------------------------------------------------

const cartoes = new Map();

function cartao(j) {
  let c = cartoes.get(j.id);
  if (!c) {
    const raiz = el('div', 'job');
    const nome = el('div', 'nome');
    const info = el('div', 'info');
    const barra = el('div', 'barra');
    const preench = el('i');
    barra.append(preench);
    const linha = el('div', 'linha');
    const fase = el('span', 'fase');
    const direita = el('span', 'direita');
    linha.append(fase, direita);
    raiz.append(nome, info, barra, linha);
    c = { raiz, nome, info, barra, preench, fase, direita };
    cartoes.set(j.id, c);
  }
  c.raiz.className = `job fase-${j.fase}`;
  c.nome.textContent = j.nome;
  c.nome.title = j.nome;
  c.info.textContent = [...quemPediu(j), j.conta, `${tipo(j)} ${tamanho(j.tamanho)}`].join(' · ');

  const comPorcentagem = j.porcentagem != null && (j.fase === 'baixando' || j.fase === 'enviando');
  c.barra.classList.toggle('indeterminada', !comPorcentagem && j.fase !== 'fila');
  c.preench.style.width = comPorcentagem ? `${Math.min(100, j.porcentagem)}%` : '';

  if (comPorcentagem) {
    c.fase.textContent = `${j.fase_texto} ${nf0.format(j.porcentagem)}%`;
    const partes = [];
    if (j.velocidade) partes.push(velocidade(j.velocidade));
    if (j.resta_s != null) partes.push(`~${duracao(j.resta_s)}`);
    c.direita.textContent = partes.join(' · ') || `${tamanho(j.feito)} de ${tamanho(j.total)}`;
  } else {
    c.fase.textContent = j.fase_texto;
    c.direita.textContent = j.fase === 'processando' ? `há ${duracao(j.fase_ha_s)}` : '';
  }
  return c.raiz;
}

function linhaFeita(j) {
  const raiz = el('div', 'feito');
  const [classe, simbolo] = {
    subiu: ['ok', '✓'], ja_estava: ['ja', '='], processando_fim: ['proc', '…'], falha: ['erro', '✕'],
    cancelado: ['ja', '⊘'],
  }[j.fase] || ['ja', '·'];
  const corpo = el('div', 'corpo');
  const nome = el('div', 'nome', j.nome);
  nome.title = j.nome;
  const tempos = [];
  if (j.baixou_s != null) tempos.push(`baixou em ${duracao(j.baixou_s)}`);
  if (j.enviou_s != null) tempos.push(`subiu em ${duracao(j.enviou_s)}`);
  const info = el('div', 'info', [...quemPediu(j), j.conta, `${tipo(j)} ${tamanho(j.tamanho)}`, ...tempos,
    j.fase === 'processando_fim' ? 'Meta ainda processando' : null, j.fase === 'ja_estava' ? 'já estava na biblioteca' : null,
    j.fase === 'cancelado' ? 'cancelado na tela' : null]
    .filter(Boolean).join(' · '));
  corpo.append(nome, info);
  if (j.fase === 'falha' && j.detalhe) corpo.append(el('div', 'erro-txt', j.detalhe));
  raiz.append(el('div', `icone ${classe}`, simbolo), corpo, el('div', 'hora', quando(j.terminou_em)));
  return raiz;
}

// --- disco ------------------------------------------------------------------------------

function limpezaTexto(l) {
  const o_que = l.arquivos ? `${l.arquivos} arquivo(s), ${tamanho(l.bytes)} liberados` : 'nada para apagar';
  return `${quando(l.em)} · ${l.tipo} · ${o_que}`;
}

function barra(i, frac) {
  const f = Math.max(0, Math.min(1, frac || 0));
  i.style.width = `${(f * 100).toFixed(1)}%`;
  i.className = f >= 1 ? 'estourada' : f >= 0.85 ? 'cheia' : '';
}

function desenharDisco(e) {
  const d = e.disco;
  if (!d) return;
  $('disco-travado').hidden = !d.travado;
  if (d.total) {
    const usado = d.total - d.livre;
    $('d-disco').textContent = `${tamanho(d.livre)} livres de ${tamanho(d.total)}`;
    barra($('b-disco'), usado / d.total);
    const m = $('m-disco');
    m.hidden = !d.livre_min;
    m.style.left = `${Math.min(100, (1 - d.livre_min / d.total) * 100).toFixed(1)}%`;
    m.title = `mínimo de ${tamanho(d.livre_min)} livres: abaixo disso não pega arquivo novo`;
  } else {
    $('d-disco').textContent = `${tamanho(d.livre)} livres`;
  }
  $('d-pasta').textContent = `${tamanho(d.usado)} de ${tamanho(d.max)}`;
  barra($('b-pasta'), d.max ? d.usado / d.max : 0);
  $('d-pasta').title = d.pasta || '';
  $('d-logs').textContent = tamanho(d.logs);

  const ls = e.limpezas || [];
  const ultima = ls[0];
  $('d-ultima').textContent = ultima
    ? `${quando(ultima.em)} · ${ultima.arquivos ? tamanho(ultima.bytes) + ' liberados' : 'nada a apagar'}`
    : '—';
  $('d-proxima').textContent = d.proxima_faxina
    ? `${quando(d.proxima_faxina)} (em ${duracao(d.proxima_faxina - e.agora)})` : '—';
  const ap = e.apagados || { arquivos: 0, bytes: 0 };
  $('d-apagados').textContent = ap.arquivos ? `${nf0.format(ap.arquivos)} arquivos · ${tamanho(ap.bytes)}` : 'nenhum ainda';

  $('d-historico').replaceChildren(...ls.slice(0, 4).map((l) => {
    const linha = el('div');
    linha.append(el('span', null, `${l.tipo}`), el('span', null, limpezaTexto(l).split(' · ').filter((_, i) => i !== 1).join(' · ')));
    return linha;
  }));
}

// --- ritmo: todos de uma vez ou em fila ---------------------------------------------------

let ritmo = null;   // o que o serviço disse por último: { modo, por_vez, teto, limite }
let alvo = null;    // o que foi clicado e ainda não voltou confirmado: a tela mostra isto, não o `ritmo`
let relogioDoEnvio = null;

function desenharRitmo(r) {
  if (!r) return;
  for (const modo of ['todos', 'fila']) {
    const b = $(`modo-${modo}`);
    b.setAttribute('aria-pressed', String(r.modo === modo));
    b.disabled = false;
  }
  $('passo').hidden = r.modo !== 'fila';
  $('por-vez').textContent = r.por_vez;
  $('menos').disabled = r.por_vez <= 1;
  $('mais').disabled = r.por_vez >= r.teto;
  $('ritmo-texto').textContent = r.modo === 'todos'
    ? `Tudo o que estiver na fila anda junto, até ${r.teto} arquivos ao mesmo tempo. A internet é dividida entre eles.`
    : r.por_vez === 1
      ? 'Um arquivo por vez: o próximo só começa quando o anterior termina. A internet toda vai para ele.'
      : `${r.por_vez} arquivos por vez: quando um termina, entra o próximo.`;
}

function pedir(mudanca) {
  if (!ritmo) return;
  const base = alvo || ritmo;
  alvo = { modo: base.modo, por_vez: base.por_vez, ...mudanca };
  alvo.por_vez = Math.max(1, Math.min(ritmo.teto, alvo.por_vez));
  $('ritmo-erro').hidden = true;
  desenharRitmo({ ...ritmo, ...alvo });
  clearTimeout(relogioDoEnvio);  // vários cliques seguidos no + ou no − viram um pedido só
  relogioDoEnvio = setTimeout(enviar, 250);
}

async function enviar() {
  const pedido = alvo;
  try {
    const resp = await fetch('/config', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ modo: pedido.modo, por_vez: pedido.por_vez }),
    });
    const corpo = await resp.json();
    if (!resp.ok) throw new Error(corpo.erro || `erro ${resp.status}`);
    ritmo = corpo;
  } catch (e) {
    const motivo = e instanceof TypeError ? 'o serviço não respondeu' : e.message;
    $('ritmo-erro').textContent = `Não deu para mudar o ritmo: ${motivo}.`;
    $('ritmo-erro').hidden = false;
  } finally {
    if (alvo === pedido) {  // senão, houve outro clique no meio: vale o mais novo
      alvo = null;
      desenharRitmo(ritmo);
    }
  }
}

$('modo-todos').addEventListener('click', () => pedir({ modo: 'todos' }));
$('modo-fila').addEventListener('click', () => pedir({ modo: 'fila' }));
$('menos').addEventListener('click', () => pedir({ por_vez: (alvo || ritmo).por_vez - 1 }));
$('mais').addEventListener('click', () => pedir({ por_vez: (alvo || ritmo).por_vez + 1 }));

// --- sistema: versão, atualização, download e envio -----------------------------------------

function textoDaAtualizacao(a) {
  const versao = a.alvo ? ` ${a.alvo}` : '';
  return {
    desligada: 'desligada',
    iniciando: 'conferindo…',
    em_dia: a.conferido_em ? `em dia (conferido às ${quando(a.conferido_em)})` : 'em dia',
    baixando: `baixando a versão${versao}`,
    drenando: `versão${versao} pronta: esperando os arquivos terminarem`,
    reiniciando: `reiniciando para a versão${versao}`,
    sem_conexao: 'sem resposta da VPS',
    sem_pacote: 'a VPS ainda não oferece atualização',
    bloqueada: `versão${versao} não ficou no ar`,
    erro: 'não conseguiu atualizar',
  }[a.situacao] || a.situacao || '—';
}

function textoDoEnvio(v) {
  if (!v) return '—';
  if (v.host) return `${HOSTS[v.host] || v.host}${v.modo === 'comparar' ? '' : ' (fixo)'}`;
  const feitas = Object.entries(v.medias || {})
    .map(([h, m]) => `${h} ${m.amostras}/${v.amostras_por_host}`).join(', ');
  return `comparando os dois hosts (${feitas})`;
}

function desenharSistema(e) {
  const a = e.atualizacao || {};
  $('s-versao').textContent = e.versao || '—';
  $('s-atualizacao').textContent = textoDaAtualizacao(a);
  $('s-atualizacao').className = ['erro', 'bloqueada'].includes(a.situacao) ? 'alerta-txt' : '';
  $('s-download').textContent = e.conexoes > 1 ? `até ${e.conexoes} conexões por arquivo` : 'uma conexão por arquivo';
  $('s-envio').textContent = textoDoEnvio(e.envio);

  const linhas = [];
  if (a.desfeita) linhas.push(`A versão ${a.desfeita} foi desfeita${a.desfeita_motivo ? ` (${a.desfeita_motivo})` : ''}; o serviço segue na anterior até sair outra.`);
  if (['erro', 'desligada', 'sem_conexao'].includes(a.situacao) && a.detalhe) linhas.push(`Atualização: ${a.detalhe}.`);
  if (e.envio && e.envio.motivo) linhas.push(`Envio de vídeo: ${e.envio.motivo}.`);
  $('s-detalhe').hidden = linhas.length === 0;
  $('s-detalhe').textContent = linhas.join(' ');

  const aviso = $('atualizando');
  aviso.hidden = !e.drenando;
  if (e.drenando) {
    aviso.textContent = `Atualização a caminho${a.alvo ? ` (versão ${a.alvo})` : ''}: os arquivos em andamento terminam, ` +
      'o serviço reinicia sozinho e a fila continua. Não precisa fazer nada.';
  }
}

// --- a tela inteira ---------------------------------------------------------------------------

let versaoDaTela = null;

function desenhar(r) {
  $('fora').hidden = r.ok;
  const ponto = $('ponto');
  if (!r.ok) {
    ponto.className = 'ponto erro';
    $('situacao').textContent = 'Serviço parado';
    return;
  }
  const e = r.estado;
  if (e.versao) {
    // o serviço se atualizou: esta tela é da versão anterior, busca a nova
    if (versaoDaTela && versaoDaTela !== e.versao) { location.reload(); return; }
    versaoDaTela = e.versao;
  }
  const vpsOk = e.vps_ok !== false;
  ponto.className = `ponto ${vpsOk ? 'ok' : 'alerta'}`;
  const ligado = `no ar há ${duracao(e.agora - e.no_ar_desde)}`;
  $('situacao').textContent = vpsOk
    ? `PC ${e.pc || ''} · conectado à VPS · ${ligado}`
    : `PC ${e.pc || ''} · sem resposta da VPS desde ${quando(e.vps_visto_em) || 'o início'}`;
  if (e.disco) $('disco').textContent = `${tamanho(e.disco.livre)} livres`;
  desenharDisco(e);
  desenharSistema(e);

  if (e.ritmo && !alvo) {
    ritmo = e.ritmo;
    desenharRitmo(ritmo);
  }
  const v = e.velocidade || {};
  $('v-baixando').textContent = velocidade(v.baixando) || '—';
  $('v-enviando').textContent = velocidade(v.enviando) || '—';

  $('n-subiram').textContent = nf0.format(e.contadores.subiram);
  $('n-ja').textContent = nf0.format(e.contadores.ja_estavam);
  $('n-falharam').textContent = nf0.format(e.contadores.falharam);
  $('n-dados').textContent = tamanho(e.contadores.bytes);

  const agora = $('agora');
  const vistos = new Set();
  e.ativos.forEach((j, i) => {
    vistos.add(j.id);
    const c = cartao(j);
    if (agora.children[i] !== c) agora.insertBefore(c, agora.children[i] || null);
  });
  for (const [id, c] of cartoes) {
    if (!vistos.has(id)) { c.raiz.remove(); cartoes.delete(id); }
  }
  $('vazio').hidden = e.ativos.length > 0;
  $('vazio').textContent = e.drenando
    ? 'Nada em andamento. Reiniciando para atualizar…' : 'Nada em andamento. Esperando o próximo /criativos…';
  $('cont-agora').textContent = e.ativos.length ? `${e.ativos.length}/${e.paralelo || '?'}` : '';

  const rec = $('recentes');
  rec.replaceChildren(...e.recentes.map(linhaFeita));
  $('sem-recentes').hidden = e.recentes.length > 0;
}

async function laco() {
  let r = { ok: false };
  const corte = new AbortController();
  const prazo = setTimeout(() => corte.abort(), 2500);
  try {
    const resp = await fetch('/estado', { cache: 'no-store', signal: corte.signal });
    if (resp.ok) r = { ok: true, estado: await resp.json() };
  } catch { /* serviço parado ou reiniciando: a tela mostra o aviso */ }
  clearTimeout(prazo);
  try { desenhar(r); } catch (e) { console.error(e); }
  setTimeout(laco, INTERVALO_MS);
}

laco();
