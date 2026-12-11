"""Rigel Edit Pro — Constelação Órion.
Biblioteca (baixador), editor automático com revisão, comandos rápidos e conversa com IA (chave de cada usuário)."""
import json, os, re, queue, secrets, shutil, threading, time, traceback, uuid, hashlib
from pathlib import Path

from fastapi import FastAPI, Request, Form, UploadFile, File
from fastapi.responses import HTMLResponse, RedirectResponse, FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from itsdangerous import URLSafeSerializer, URLSafeTimedSerializer, BadSignature

import pipeline as P
import comandos as C
import idiomas as I
import ia as IA

BASE = Path(__file__).parent
DADOS = Path(os.environ.get("RIGEL_DADOS", "/dados"))
JOBS, BIB, USR = DADOS / "jobs", DADOS / "biblioteca", DADOS / "usuarios"
VINHETA = DADOS / "vinheta.mp4"  # 07/12: vinheta do canal (Configurações), usada por "abre/fecha com a vinheta"
for d in (JOBS, BIB, USR):
    d.mkdir(parents=True, exist_ok=True)
SEGREDO = os.environ.get("RIGEL_SEGREDO") or secrets.token_hex(32)
MODELO = os.environ.get("WHISPER_MODELO", "small")
assinador = URLSafeSerializer(SEGREDO, salt="rigel")
envio_ass = URLSafeTimedSerializer(SEGREDO, salt="playout")  # 07/12: links "Enviar ao playout" (sem login, vencem)
ENVIO_DIAS = 7


def _usuarios():
    """RIGEL_USUARIOS="kennedy:senha1,carlos:senha2" (ou só RIGEL_SENHA para um usuário 'admin')."""
    u = {}
    for par in (os.environ.get("RIGEL_USUARIOS") or "").split(","):
        if ":" in par:
            n, s = par.split(":", 1)
            u[n.strip().lower()] = s.strip()
    if not u and os.environ.get("RIGEL_SENHA"):
        u["admin"] = os.environ["RIGEL_SENHA"]
    return u


USUARIOS = _usuarios()

app = FastAPI(title="Rigel Edit Pro")
app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
tpl = Jinja2Templates(directory=BASE / "templates")
tpl.env.filters["mmss"] = P.mmss
ETAPAS = {"juntando": "Juntando vídeos", "fila": "Na fila", "baixando": "Baixando", "analisando": "Analisando", "revisao": "Em revisão",
          "renderizando": "Renderizando", "pronto": "Pronto", "erro": "Erro", "traduzindo": "Traduzindo",
          "dublando": "Dublando", "legendando": "Gravando a legenda"}


# ---------------------------------------------------------------- armazenamento
def _ler(p: Path):
    return json.loads(p.read_text()) if p.exists() else None


TRAVA = threading.RLock()


def _gravar(p: Path, d):
    with TRAVA:
        tmp = p.with_name(p.name + f".{uuid.uuid4().hex[:6]}.tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1))
        tmp.replace(p)


def mexer_job(jid, **campos):
    """Atualiza só alguns campos relendo o arquivo (não apaga o que o usuário mudou no meio do render)."""
    with TRAVA:
        j = ler_job(jid)
        if j is None:
            return None
        j.update(campos)
        gravar_job(j)
        return j


ler_job = lambda jid: _ler(JOBS / jid / "job.json")
gravar_job = lambda j: _gravar(JOBS / j["id"] / "job.json", j)
ler_item = lambda lid: _ler(BIB / lid / "item.json")
gravar_item = lambda it: _gravar(BIB / it["id"] / "item.json", it)


def lista_jobs():
    js = [_ler(p / "job.json") for p in JOBS.iterdir() if (p / "job.json").exists()]
    return sorted([j for j in js if j], key=lambda j: j["criado"], reverse=True)


def lista_bib():
    its = [_ler(p / "item.json") for p in BIB.iterdir() if (p / "item.json").exists()]
    return sorted([i for i in its if i], key=lambda i: i["criado"], reverse=True)


def cfg_usuario(nome):
    return _ler(USR / f"{hashlib.sha1(nome.encode()).hexdigest()[:12]}.json") or {}


def salvar_cfg(nome, cfg):
    _gravar(USR / f"{hashlib.sha1(nome.encode()).hexdigest()[:12]}.json", cfg)


def novo_id():
    return time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]


# ---------------------------------------------------------------- fila única (um trabalho pesado por vez)
fila: "queue.Queue[tuple]" = queue.Queue()         # edição: analisar, renderizar, clipes
fila_rapida: "queue.Queue[tuple]" = queue.Queue()  # 01/12: baixar, legendar, traduzir (não esperam a edição)
fila_lenta: "queue.Queue[tuple]" = queue.Queue()   # 04/12: dublagem (horas no servidor) em fila própria: não segura mais legenda/tradução
_TRAVAS: dict = {}                                   # 04/12: um trabalho por vídeo por vez (duas filas não gravam o mesmo vídeo juntas)


def enfileirar(t):
    """04/12 (Kennedy: "24 horas para legendar"): dublagem vai para a fila lenta; o resto, para a rápida."""
    tipo = t[0]
    lenta = tipo == "dublar" or (tipo == "pacote" and len(t) > 3 and t[3] != "legenda")
    (fila_lenta if lenta else fila_rapida).put(t)


def _trava(ident):
    return _TRAVAS.setdefault(ident, threading.Lock())


def tarefa_baixar(it):
    pasta = BIB / it["id"]
    it["etapa"] = "baixando"; gravar_item(it)
    if it.get("link"):
        res = P.baixar(it["link"], pasta, it.get("idioma_pedido") or "")
        it.update(res)
    m = P.analisar_midia(Path(it["arquivo"]))
    it["duracao"] = m["duracao"]
    if not (pasta / "video.jpg").exists():
        P.quadro(Path(it["arquivo"]), min(5, m["duracao"] / 3), pasta / "video.jpg")
    it.setdefault("versoes", [{"nome": "Original", "arquivo": it["arquivo"]}])
    # 01/12: áudio no idioma pedido (dublagem automática do YouTube) — diz claramente se veio ou não
    ped = (it.get("idioma_pedido") or "").lower()
    if ped and it.get("link"):
        veio = (it.get("idioma_audio") or "").lower()
        nome = I.NOMES.get(ped, ped)
        if veio.startswith(ped):
            it["aviso_audio"] = f"Áudio em {nome}: faixa do YouTube ✓"
        else:
            orig = I.NOMES.get(veio.split("-")[0], veio) if veio else "idioma original"
            it["aviso_audio"] = f"O YouTube não tem áudio em {nome} neste vídeo: veio o original ({orig})."
            if it.get("dublar_se_faltar"):
                it["aviso_audio"] += " Dublando no Rigel (grátis)…"
                enfileirar(("pacote", it["id"], ped, "audio", "gratis", "baixo", it.get("pedido_usuario")))
    it["etapa"] = "pronto"; gravar_item(it)
    if it.get("editar_depois"):
        criar_job_de_item(it, it["versoes"][0]["arquivo"])
    # 01/12: escolhido na subida — só legenda ou só dublagem, direto (sem passar pela edição)
    if it.get("pedido") == "traduzir":
        enfileirar(("pacote", it["id"], it.get("pedido_idioma") or "pt", it.get("pedido_oque") or "legenda",
                         it.get("pedido_provedor") or "gratis", it.get("pedido_posicao") or "baixo", it.get("pedido_usuario")))


def _reusar_transcricao(it):
    """Se o editor já transcreveu este vídeo, a biblioteca usa a mesma transcrição (não transcreve 2 vezes)."""
    dest = BIB / it["id"] / "transcricao.json"
    if dest.exists():
        return
    for j in lista_jobs():
        f = JOBS / j["id"] / "transcricao.json"
        if j.get("item") == it["id"] and j.get("arquivo") == it.get("arquivo") and f.exists():
            shutil.copy(f, dest)
            return


def _avisar_editor(it, nome, arquivo):
    """01/12: quando a legenda/dublagem fica pronta, avisa no chat do editor desse vídeo, com o link de baixar."""
    url = f"/biblioteca/{it['id']}/arquivo/{Path(arquivo).name}"
    for j in lista_jobs():
        if j.get("item") == it["id"]:
            with TRAVA:
                x = ler_job(j["id"])
                x.setdefault("chat", []).append({"de": "rigel", "modo": "rapido", "texto":
                    f"Pronto: {nome}. Assistir ou baixar: {url} (também na Biblioteca, em Idiomas e arquivos)."})
                gravar_job(x)


def tarefa_pacote(it, para, oque, provedor, posicao, usuario):
    """01/12: tradução escolhida pelo Kennedy — só legenda, só áudio dublado, ou os dois (áudio dublado + legenda gravada)."""
    if oque == "legenda":
        return tarefa_traduzir(it, para, True, posicao)
    tarefa_dublar(it, para, provedor, usuario)
    if oque != "ambos":
        return
    it = ler_item(it["id"])
    dub = next((v for v in reversed(it["versoes"]) if v["nome"].startswith(f"Dublado {I.NOMES.get(para, para)}")), None)
    if not dub:
        raise RuntimeError("A dublagem não gerou o vídeo.")
    it["etapa"] = "legendando"; gravar_item(it)
    srt = I.legenda_no_idioma(it, BIB / it["id"], para, MODELO)
    saida = BIB / it["id"] / f"dublado-legendado.{para}.mp4"
    P.queimar_legenda(Path(dub["arquivo"]), srt, saida, posicao)
    nome = f"Dublado + legendado {I.NOMES.get(para, para)}"
    it["versoes"] = [v for v in it["versoes"] if v["arquivo"] != str(saida)] + [{"nome": nome, "arquivo": str(saida)}]
    it["etapa"] = "pronto"; gravar_item(it)
    _avisar_editor(it, nome, saida)


def tarefa_traduzir(it, para, queimar=False, posicao="baixo"):
    it["etapa"] = "traduzindo"; gravar_item(it)
    _reusar_transcricao(it)
    srt = I.legenda_no_idioma(it, BIB / it["id"], para, MODELO)
    if queimar:  # legenda gravada no vídeo (nova versão na biblioteca)
        it["etapa"] = "legendando"; gravar_item(it)
        saida = BIB / it["id"] / f"legendado.{para}.mp4"
        P.queimar_legenda(Path(it["arquivo"]), srt, saida, posicao)
        nome = f"Legendado {I.NOMES.get(para, para)}"
        it["versoes"] = [v for v in it["versoes"] if v["arquivo"] != str(saida)] + [{"nome": nome, "arquivo": str(saida)}]
        it["etapa"] = "pronto"; gravar_item(it)
        _avisar_editor(it, nome, saida)
        return
    it["etapa"] = "pronto"; gravar_item(it)
    _avisar_editor(it, f"legenda {I.NOMES.get(para, para)} (SRT)", srt)


def tarefa_dublar(it, para, provedor, usuario):
    pasta = BIB / it["id"]
    it["etapa"] = "dublando"; it["progresso"] = 0; gravar_item(it)
    _reusar_transcricao(it)

    def prog(p):
        it["progresso"] = round(p); gravar_item(it)
    if provedor == "ia":  # 01/12: dublagem IA profissional (vozes originais clonadas, música e efeitos preservados)
        saida = I.dublar_ia(Path(it["arquivo"]), para, pasta, cfg_usuario(usuario), it.get("idioma_audio") or "", prog)
        it["versoes"] = [v for v in it["versoes"] if v["arquivo"] != str(saida)] + [{"nome": f"Dublado {I.NOMES.get(para, para)} (IA)", "arquivo": str(saida)}]
        it["etapa"] = "pronto"; it["progresso"] = 100; gravar_item(it)
        _avisar_editor(it, f"Dublado {I.NOMES.get(para, para)} (IA)", saida)
        return
    srt = I.legenda_no_idioma(it, pasta, para, MODELO)
    gravar_item(it)
    cues = P.ler_srt(srt)
    if provedor == "gratis":  # 01/12: grátis realista (Kokoro + trilha separada pelo Demucs)
        saida = I.dublar_gratis(Path(it["arquivo"]), cues, para, pasta, DADOS / "vozes", prog)
        nome = f"Dublado {I.NOMES.get(para, para)} (grátis)"
        it["versoes"] = [v for v in it["versoes"] if v["arquivo"] != str(saida)] + [{"nome": nome, "arquivo": str(saida)}]
        it["etapa"] = "pronto"; it["progresso"] = 100; gravar_item(it)
        _avisar_editor(it, nome, saida)
        return
    saida = I.dublar(Path(it["arquivo"]), cues, para, pasta, provedor, cfg_usuario(usuario), DADOS / "vozes", prog)
    nome = f"Dublado {I.NOMES.get(para, para)} ({'Piper' if provedor == 'piper' else 'ElevenLabs'})"
    it["versoes"] = [v for v in it["versoes"] if v["arquivo"] != str(saida)] + [{"nome": nome, "arquivo": str(saida)}]
    it["etapa"] = "pronto"; it["progresso"] = 100; gravar_item(it)
    _avisar_editor(it, nome, saida)


def tarefa_analisar(job):
    """01/12: o editor funciona JÁ — vídeo, linha do tempo, onda e pausas saem em segundos; a transcrição vem depois,
    com porcentagem real, e os cortes que você fizer enquanto isso são mantidos."""
    pasta = JOBS / job["id"]
    jid = job["id"]
    arq = Path(job["arquivo"])
    midia = P.analisar_midia(arq)
    mexer_job(jid, etapa="analisando", midia=midia, fase="Preparando o vídeo", progresso=2)
    if not P.navegador_toca(midia) and not (pasta / "previa.mp4").exists():
        mexer_job(jid, fase="Preparando a prévia para o navegador (formato do arquivo não toca direto)")
        P.previa_navegador(arq, pasta / "previa.mp4")
        mexer_job(jid, previa="previa.mp4")
    P.forma_de_onda(arq, pasta / "onda.png")  # áudio: rápido
    mexer_job(jid, silencios=P.achar_silencios(arq, midia["duracao"]), fase="Montando a linha do tempo", progresso=4)
    P.tira_de_quadros(arq, midia["duracao"], pasta / "tira.jpg")
    mexer_job(jid, fase="Transcrevendo", progresso=5, tira=True)
    ult = [0.0]

    def prog(p):
        if time.time() - ult[0] > 3:
            ult[0] = time.time(); mexer_job(jid, progresso=round(5 + p * 0.9))
    transc = P.transcrever(arq, pasta, MODELO, job.get("idioma") or None, prog, midia["duracao"])
    mexer_job(jid, fase="Procurando as chamadas", progresso=96)
    auto = P.achar_chamadas(transc)
    fim = P.sugerir_tela_final(transc, midia["duracao"])
    if fim:
        auto.append(fim)
    (pasta / "quadros").mkdir(exist_ok=True)
    for i, c in enumerate(sorted(auto, key=lambda c: c["t0"])):
        c["id"] = f"c{i}"
        q = pasta / "quadros" / f"{c['id']}.jpg"
        P.quadro(arq, (c["t0"] + min(c["t1"], c["t0"] + 4)) / 2, q)
        c["quadro"] = q.name
    with TRAVA:  # junta com o que o usuário já cortou durante a análise
        j = ler_job(jid)
        manuais = [c for c in j.get("cortes", []) if c.get("tipo") == "manual"]
        j.update(cortes=sorted(auto + manuais, key=lambda c: c["t0"]), idioma_detectado=transc.get("idioma"),
                 etapa="revisao", fase="", progresso=100)
        j.setdefault("chat", []).append({"de": "rigel", "modo": "rapido", "texto":
            f"Analisei o vídeo. Achei {len([c for c in auto if c['tipo'] == 'chamada'])} chamadas"
            f"{', a tela final' if fim else ''} e {len(j.get('silencios', []))} pausas longas. "
            "Confira na lista ou me diga o que mudar. Escreva “ajuda” para ver os comandos."})
        gravar_job(j)


def tarefa_render(job):
    pasta = JOBS / job["id"]
    jid = job["id"]
    mexer_job(jid, etapa="renderizando", progresso=0)
    ult = [0.0]

    def prog(p):
        if time.time() - ult[0] > 2:
            ult[0] = time.time(); mexer_job(jid, progresso=round(p))
    cortes = job.get("cortes", []) + (job.get("silencios", []) if job.get("usar_silencios", True) else [])
    vin = job.get("vinheta") or {}
    trecho = vin.get("trecho")  # vinheta de abertura do próprio vídeo (padrão)
    if (vin.get("inicio") or vin.get("fim")) and not trecho and not VINHETA.exists():
        trecho = P.abertura(Path(job["arquivo"]), (_ler(pasta / "transcricao.json") or {}).get("palavras", []), job["midia"]["duracao"])
    sem_vin = bool((vin.get("inicio") or vin.get("fim")) and not trecho and not VINHETA.exists())
    if sem_vin:  # 07/12: não trava o render por falta da vinheta; faz sem e avisa
        vin = {}
    fonte_vin = Path(job["arquivo"]) if trecho else (VINHETA if VINHETA.exists() else None)
    saida, segs, dur = P.renderizar(Path(job["arquivo"]), pasta, cortes, job["midia"]["duracao"],
                                    job.get("look", "docu"), job.get("destino", "playout"), prog, realce=bool(job.get("realce")),
                                    vinheta=fonte_vin, vin_inicio=bool(vin.get("inicio")), vin_fim=bool(vin.get("fim")),
                                    vin_trecho=tuple(trecho) if trecho else None)
    arq = Path(job["arquivo"])
    P.gerar_edl(segs, arq.name, job["midia"]["fps"], pasta / "rigel_davinci.edl")
    P.gerar_xml_fcp7(segs, arq, job["midia"], pasta / "rigel_filmora_davinci_premiere.xml", job.get("titulo") or "Rigel")
    tr = _ler(pasta / "transcricao.json") or {}
    if tr.get("palavras"):
        ini = 0.0 if not vin.get("inicio") else (trecho[1] - trecho[0]) if trecho else P.duracao(VINHETA) if VINHETA.exists() else 0.0
        P.srt_editado(tr["palavras"], segs, pasta / "rigel_legenda.srt", round(ini * P.FPS) / P.FPS)
    (pasta / "rigel_clipes_capcut.zip").unlink(missing_ok=True)
    with TRAVA:
        j = ler_job(jid)
        j.update(etapa="pronto", progresso=100, duracao_final=dur, saida=saida.name, renderizado_em=time.time(),
                 segmentos=segs, clipes=None)
        j.setdefault("chat", []).append({"de": "rigel", "modo": "rapido", "texto":
            f"Pronto: {P.mmss(j['midia']['duracao'])} → {P.mmss(dur)}. Veja em Final ou na aba Exportar "
            "(MP4, XML para Filmora/DaVinci/Premiere, clipes para CapCut, legenda)."
            + ("\n⚠ Saiu SEM a vinheta: não achei a abertura do vídeo. Diga onde ela está, ex.: “a vinheta é de 00:00 a 00:12”, e toque em Renderizar."
               if sem_vin else "")})
        gravar_job(j)


def tarefa_clipes(job):
    pasta = JOBS / job["id"]
    mexer_job(job["id"], clipes="gerando", progresso_clipes=0)
    P.pacote_clipes(Path(job["arquivo"]), job["segmentos"], pasta, lambda p: mexer_job(job["id"], progresso_clipes=round(p)))
    mexer_job(job["id"], clipes="pronto")


def tarefa_episodio(job):
    """11/12 (Kennedy): varios videos curtos -> UM episodio. Tira os creditos do fim de cada um (menos do ultimo,
    que fecha o episodio) e junta tudo em 1080p; depois segue o fluxo normal (analise, cortes, render)."""
    import subprocess
    import comandos as C
    pasta = JOBS / job["id"]
    partes, resumo = [], []
    ids = job.get("partes_ids") or []
    for n, lid in enumerate(ids):
        it = ler_item(lid)
        if it and it.get("etapa") in ("fila", "baixando"):
            time.sleep(3)
            fila.put(("episodio", job["id"]))   # ainda baixando: volta para o fim da fila (nao trava a fila)
            return
        if not it or not it.get("arquivo") or it.get("etapa") == "erro":
            raise RuntimeError(f"O vídeo {n + 1} não está pronto na biblioteca.")
        m = P.analisar_midia(Path(it["arquivo"]))
        ini, fim = 0.0, m["duracao"]
        if job.get("tirar_creditos", True) and n < len(ids) - 1:
            x = C._detectar({"midia": {"duracao": m["duracao"]}, "arquivo": it["arquivo"]}, "fim")
            if x is not None and m["duracao"] - x < m["duracao"] * 0.5:
                fim = x
        if job.get("tirar_espera") and n > 0:
            x = C._detectar({"midia": {"duracao": m["duracao"]}, "arquivo": it["arquivo"]}, "ini")
            if x is not None and x < fim * 0.5:
                ini = x
        partes.append((it["arquivo"], ini, fim))
        corte = []
        if ini > 0:
            corte.append(f"começo até {P.mmss(ini)}")
        if fim < m["duracao"] - 0.05:
            corte.append(f"créditos a partir de {P.mmss(fim)} ({m['duracao'] - fim:.0f} s)")
        resumo.append(f"{n + 1}. {it.get('titulo', '')[:60]}: " + (", ".join(corte) if corte else "inteiro"))
        mexer_job(job["id"], progresso=round((n + 1) / len(ids) * 30))
    cmd = ["ffmpeg", "-nostdin", "-y", "-v", "error"]
    fc = ""
    for i, (arq, a, b) in enumerate(partes):
        cmd += ["-ss", "%.3f" % a, "-t", "%.3f" % (b - a), "-i", arq]
        fc += (f"[{i}:v:0]scale=1920:1080:force_original_aspect_ratio=decrease,pad=1920:1080:(ow-iw)/2:(oh-ih)/2:black,"
               f"setsar=1,fps=30,format=yuv420p[v{i}];[{i}:a:0]aresample=48000:async=1,aformat=sample_fmts=fltp:channel_layouts=stereo[a{i}];")
    fc += "".join(f"[v{i}][a{i}]" for i in range(len(partes))) + f"concat=n={len(partes)}:v=1:a=1[v][a]"
    saida = pasta / "episodio.mp4"
    cmd += ["-filter_complex", fc, "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
            "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(saida)]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0 or not saida.exists():
        raise RuntimeError("Não consegui juntar os vídeos: " + (r.stderr or "")[-400:])
    job = ler_job(job["id"])
    job.update(arquivo=str(saida), etapa="fila")
    job.setdefault("chat", []).append({"de": "rigel", "modo": "rapido", "texto":
        f"Juntei {len(partes)} vídeos num episódio. O que tirei de cada um:\n" + "\n".join(resumo) +
        "\nOs créditos do último ficaram para fechar o episódio."})
    gravar_job(job)
    tarefa_analisar(job)


def trabalhador(f):
    while True:
        tipo, ident, *extra = f.get()
        with _trava(ident):
            _executar(tipo, ident, extra)


def _executar(tipo, ident, extra):
        alvo = ler_item(ident) if tipo in ("baixar", "traduzir", "dublar", "pacote") else ler_job(ident)
        if not alvo:
            return
        try:
            {"baixar": lambda: tarefa_baixar(alvo), "traduzir": lambda: tarefa_traduzir(alvo, *extra),
             "pacote": lambda: tarefa_pacote(alvo, *extra),
             "dublar": lambda: tarefa_dublar(alvo, *extra), "analisar": lambda: tarefa_analisar(alvo),
             "renderizar": lambda: tarefa_render(alvo), "clipes": lambda: tarefa_clipes(alvo),
             "episodio": lambda: tarefa_episodio(alvo)}[tipo]()
        except Exception as e:
            traceback.print_exc()
            if tipo in ("baixar", "traduzir", "dublar", "pacote"):
                alvo.update(etapa="erro", erro=str(e)[:1200]); gravar_item(alvo)
            elif tipo == "clipes":
                mexer_job(ident, clipes="erro", erro_clipes=str(e)[:600])
            else:
                with TRAVA:  # 07/12: o motivo do erro aparece no chat do editor (antes só "Erro" no topo)
                    j = ler_job(ident) or {}
                    if j:
                        j.update(etapa="erro", erro=str(e)[:1200])
                        j.setdefault("chat", []).append({"de": "rigel", "modo": "rapido", "texto":
                            f"⚠ {'O render' if tipo == 'renderizar' else 'A análise'} falhou: {str(e)[:500]}\nToque em Renderizar para tentar de novo."})
                        gravar_job(j)


def retomar():
    for it in lista_bib():
        if it["etapa"] in ("fila", "baixando"):
            enfileirar(("baixar", it["id"]))
        elif it["etapa"] in ("traduzindo", "dublando", "legendando"):
            it.update(etapa="erro", erro="O servidor reiniciou no meio. Peça de novo."); gravar_item(it)
    for j in lista_jobs():
        if j["etapa"] == "juntando":
            fila.put(("episodio", j["id"]))
        elif j["etapa"] in ("fila", "analisando") and not j.get("midia"):
            fila.put(("analisar", j["id"]))
        elif j["etapa"] in ("fila", "renderizando") and j.get("midia"):
            fila.put(("renderizar", j["id"]))


threading.Thread(target=trabalhador, args=(fila,), daemon=True).start()
threading.Thread(target=trabalhador, args=(fila_rapida,), daemon=True).start()
threading.Thread(target=trabalhador, args=(fila_lenta,), daemon=True).start()
retomar()


def criar_resumo(job, trechos, soma, abre, fecha, vin_trecho=None):
    """07/12: projeto novo com só os trechos escolhidos (o projeto de origem não muda). Reaproveita transcrição e linha do tempo."""
    jid = novo_id()
    pasta, origem = JOBS / jid, JOBS / job["id"]
    pasta.mkdir(parents=True)
    for n in ("transcricao.json", "onda.png", "tira.jpg", "previa.mp4"):
        if (origem / n).exists():
            shutil.copy2(origem / n, pasta / n)
    dur = job["midia"]["duracao"]
    nj = {k: job.get(k) for k in ("item", "arquivo", "midia", "look", "destino", "realce", "canal", "idioma", "idioma_detectado", "previa", "tira")}
    nj.update(id=jid, criado=time.time(), titulo=f"{job.get('titulo') or 'Vídeo'} · Corte {P.mmss(soma)[:5]}", etapa="fila", progresso=0,
              usar_silencios=False, silencios=job.get("silencios") or [], cortes=C.R.cortes_de(trechos, dur),
              vinheta={"inicio": bool(abre), "fim": bool(fecha), "trecho": vin_trecho}, chat=[{"de": "rigel", "modo": "rapido", "texto":
              f"Corte com os pontos mais importantes de “{job.get('titulo')}”: {len(trechos)} trechos, {P.mmss(soma)}. "
              "Renderizando. Para ajustar: “mantém só 00:10-00:25, …”, “desfaz”, ou ligue/desligue os trechos na lista."}])
    gravar_job(nj)
    fila.put(("renderizar", jid))
    return nj


def criar_job_de_item(it, arquivo, titulo=None):
    jid = novo_id()
    (JOBS / jid).mkdir(parents=True)
    job = {"id": jid, "criado": time.time(), "titulo": titulo or it.get("titulo"), "item": it["id"],
           "arquivo": arquivo, "look": "docu", "destino": "playout", "usar_silencios": True, "etapa": "fila",
           "canal": it.get("canal", "Raíces"), "chat": [], "cortes": [], "silencios": []}
    gravar_job(job)
    fila.put(("analisar", jid))
    return job


# ---------------------------------------------------------------- login
# Login com a conta do Órion (orionplayout.live): admin geral ou e-mails em RIGEL_ORION_EMAILS
ORION_URL = os.environ.get("RIGEL_ORION_URL", "https://orionplayout.live").rstrip("/")
ORION_EMAILS = {e.strip().lower() for e in os.environ.get("RIGEL_ORION_EMAILS", "").split(",") if e.strip()}


def login_orion(email, senha):
    """Confere e-mail e senha no Órion. Devolve o e-mail se puder entrar no Rigel, senão None."""
    import urllib.request, urllib.error
    try:
        req = urllib.request.Request(ORION_URL + "/enviar/login", method="POST",
                                     data=json.dumps({"email": email, "senha": senha}).encode(),
                                     headers={"Content-Type": "application/json", "User-Agent": "Rigel Edit Pro"})
        with urllib.request.urlopen(req, timeout=15) as r:
            us = json.loads(r.read().decode() or "{}")
            ck = (r.headers.get("Set-Cookie") or "").split(";")[0]
        if ck:  # fecha a sessão aberta no Órion; o Rigel tem a dele
            try:
                urllib.request.urlopen(urllib.request.Request(ORION_URL + "/enviar/logout", method="POST", data=b"{}",
                                       headers={"Cookie": ck, "Content-Type": "application/json"}), timeout=10)
            except Exception:
                pass
    except (urllib.error.URLError, ValueError, OSError):
        return None
    em = (us.get("email") or "").lower()
    if em and (us.get("geral") or us.get("papel") == "admin" or em in ORION_EMAILS):
        return em
    return None


def usuario(req: Request):
    try:
        n = assinador.loads(req.cookies.get("rigel", ""))
    except BadSignature:
        return None
    if n in USUARIOS or (isinstance(n, str) and n.startswith("orion:")):
        return n
    return None


@app.middleware("http")
async def protege(req: Request, call_next):
    # 07/12 (Kennedy: "colou o link, baixa"): os VÍDEOS prontos abrem sem login, para o playout baixar pelo link copiado
    livre = (req.url.path.startswith(("/static", "/playout/")) or req.url.path in ("/entrar", "/saude")
             or bool(re.match(r"^/(biblioteca|job)/[\w-]+/arquivo/[^/]+\.(mp4|mov|mkv)$", req.url.path, re.I)))
    if not livre and not usuario(req):
        if req.url.path.startswith("/api/"):
            return JSONResponse({"erro": "sessão expirada"}, 401)
        return RedirectResponse("/entrar", 303)
    return await call_next(req)


@app.get("/saude")
def saude():
    return {"ok": True}


@app.get("/entrar", response_class=HTMLResponse)
def entrar_form(req: Request, erro: str = ""):
    return tpl.TemplateResponse(req, "entrar.html", {"erro": erro, "multi": True})


@app.post("/entrar")
def entrar(nome: str = Form("admin"), senha: str = Form(...)):
    time.sleep(0.5)
    nome = (nome or "admin").strip().lower()
    if nome in USUARIOS and secrets.compare_digest(senha, USUARIOS[nome]):
        pass
    elif "@" in nome and (em := login_orion(nome, senha)):
        nome = "orion:" + em
    else:
        return RedirectResponse("/entrar?erro=1", 303)
    r = RedirectResponse("/", 303)
    r.set_cookie("rigel", assinador.dumps(nome), httponly=True, samesite="lax", max_age=60 * 60 * 24 * 30,
                 secure=os.environ.get("RIGEL_HTTPS", "1") == "1")
    return r


@app.get("/sair")
def sair():
    r = RedirectResponse("/entrar", 303)
    r.delete_cookie("rigel")
    return r


# ---------------------------------------------------------------- páginas
@app.get("/", response_class=HTMLResponse)
def inicio(req: Request):
    return tpl.TemplateResponse(req, "inicio.html", {"itens": lista_bib(), "jobs": lista_jobs(), "etapas": ETAPAS,
                                                     "nomes": I.NOMES, "usuario": usuario(req),
                                                     "tem_eleven": bool(cfg_usuario(usuario(req)).get("eleven_chave"))})


@app.get("/editor/{jid}", response_class=HTMLResponse)
def editor(req: Request, jid: str):
    job = ler_job(jid)
    if not job:
        return RedirectResponse("/", 303)
    cfg = cfg_usuario(usuario(req))
    return tpl.TemplateResponse(req, "editor.html", {"job": job, "usuario": usuario(req), "tem_ia": bool(cfg.get("ia_chave")),
                                                     "ia_nome": IA.PROVEDORES.get(cfg.get("ia_provedor") or "anthropic")["nome"]})


@app.get("/config", response_class=HTMLResponse)
def config(req: Request, ok: str = ""):
    cfg = cfg_usuario(usuario(req))
    seguro = {k: v for k, v in cfg.items() if "chave" not in k}
    seguro["tem_ia"] = bool(cfg.get("ia_chave"))
    seguro["tem_eleven"] = bool(cfg.get("eleven_chave"))
    seguro["tem_cookies"] = P.COOKIES_YT.exists()
    seguro["tem_vinheta"] = VINHETA.exists()
    return tpl.TemplateResponse(req, "config.html", {"cfg": seguro, "usuario": usuario(req), "ok": ok,
                                                     "provedores": IA.PROVEDORES})


@app.post("/config")
async def config_salvar(req: Request):
    nome = usuario(req)
    cfg = cfg_usuario(nome)
    f = await req.form()
    for k in ("ia_provedor", "ia_modelo", "ia_base", "eleven_voz", "eleven_modelo"):
        cfg[k] = (f.get(k) or "").strip()
    for k in ("ia_chave", "eleven_chave"):       # só troca se digitar algo; nunca é devolvida à tela
        v = (f.get(k) or "").strip()
        if v:
            cfg[k] = v
        if f.get(f"apagar_{k}"):
            cfg.pop(k, None)
    salvar_cfg(nome, cfg)
    ck = f.get("yt_cookies")
    if ck is not None and getattr(ck, "filename", ""):
        txt = (await ck.read()).decode("utf-8", "ignore")
        if "youtube.com" not in txt:
            return RedirectResponse("/config?ok=cookies_invalidos", 303)
        fd = os.open(str(P.COOKIES_YT), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(txt)
    vf = f.get("vinheta")
    if vf is not None and getattr(vf, "filename", ""):
        tmp = DADOS / "vinheta.tmp"
        with open(tmp, "wb") as fh:
            while True:
                b = await vf.read(1 << 20)
                if not b:
                    break
                fh.write(b)
        try:
            ok = P.duracao(tmp) > 0.2 and "video" in P.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(tmp)]).stdout
        except Exception:
            ok = False
        if not ok:  # vinheta sem áudio serve; sem vídeo, não
            tmp.unlink(missing_ok=True)
            return RedirectResponse("/config?ok=vinheta_invalida", 303)
        os.replace(tmp, VINHETA)
    if f.get("apagar_vinheta"):
        VINHETA.unlink(missing_ok=True)
    if f.get("apagar_cookies"):
        P.COOKIES_YT.unlink(missing_ok=True)
    return RedirectResponse("/config?ok=1", 303)


# ---------------------------------------------------------------- biblioteca
@app.post("/importar")
async def importar(link: str = Form(""), titulo: str = Form(""), idioma: str = Form(""), canal: str = Form("Raíces"),
                   destino: str = Form("biblioteca"), autorizado: str = Form(""), arquivo: UploadFile | None = File(None),
                   pedido_idioma: str = Form("pt"), envio: str = Form(""), envio_nome: str = Form(""),
                   pedido_provedor: str = Form("gratis"), dublar_se_faltar: str = Form(""), pedido_oque: str = Form("legenda"), pedido_posicao: str = Form("baixo"),
                   req: Request = None):
    if not autorizado:
        return RedirectResponse("/?erro=autorizacao", 303)
    lid = novo_id()
    pasta = BIB / lid
    pasta.mkdir(parents=True)
    it = {"id": lid, "criado": time.time(), "titulo": titulo or link or (arquivo.filename if arquivo else lid),
          "link": link.strip(), "idioma_pedido": idioma, "canal": canal, "etapa": "fila", "legendas": [],
          "editar_depois": destino == "editar", "pedido": "traduzir" if destino == "traduzir" else "",
          "pedido_oque": pedido_oque if pedido_oque in ("legenda", "audio", "ambos") else "legenda",
          "pedido_posicao": pedido_posicao if pedido_posicao in P.POSICOES else "baixo",
          "pedido_idioma": pedido_idioma, "pedido_provedor": pedido_provedor if pedido_provedor in ("ia", "gratis", "piper") else "gratis",
          "pedido_usuario": usuario(req) if req else None, "dublar_se_faltar": bool(dublar_se_faltar)}
    up = UPL / re.sub(r"[^a-f0-9]", "", envio)[:32] if envio else None
    if up and up.is_file():  # 01/12: arquivo já subiu em pedaços paralelos (/api/envio)
        dest = pasta / f"video{(Path(envio_nome).suffix.lower() or '.mp4')[:6]}"
        shutil.move(str(up), dest)
        it.update(arquivo=str(dest), link="", titulo=titulo or Path(envio_nome).stem or lid)
    elif arquivo and arquivo.filename:
        dest = pasta / f"video{Path(arquivo.filename).suffix.lower() or '.mp4'}"
        with dest.open("wb") as fh:
            shutil.copyfileobj(arquivo.file, fh, 8 * 1024 * 1024)
        it.update(arquivo=str(dest), link="", titulo=titulo or Path(arquivo.filename).stem)
    elif not it["link"]:
        shutil.rmtree(pasta)
        return RedirectResponse("/?erro=sem_video", 303)
    gravar_item(it)
    enfileirar(("baixar", lid))
    return RedirectResponse("/#biblioteca", 303)


# ---------------------------------------------------------------- envio em pedaços (01/12)
# O navegador corta o arquivo em pedaços de 8 MB e manda 4 ao mesmo tempo (bem mais rápido em link longo, ex.: Brasil → Europa).
# Cada pedaço é gravado direto na posição certa; pedaço que falhar o navegador manda de novo.
UPL = DADOS / "envios"
UPL.mkdir(parents=True, exist_ok=True)


@app.post("/api/envio")
async def envio_novo(req: Request):
    d = await req.json()
    tam = int(d.get("tamanho") or 0)
    if tam <= 0 or tam > 60 * 1024 ** 3:
        return JSONResponse({"erro": "Arquivo inválido."}, 400)
    for f in UPL.glob("*"):  # sobras de envios abandonados (mais de 2 dias)
        if time.time() - f.stat().st_mtime > 2 * 86400:
            f.unlink(missing_ok=True)
    uid = secrets.token_hex(16)
    with open(UPL / uid, "wb") as fh:
        fh.truncate(tam)
    return {"id": uid}


@app.put("/api/envio/{uid}/{ini}")
async def envio_pedaco(uid: str, ini: int, req: Request):
    f = UPL / re.sub(r"[^a-f0-9]", "", uid)[:32]
    if not f.is_file() or ini < 0 or ini >= f.stat().st_size:
        return JSONResponse({"erro": "Envio não encontrado."}, 404)
    n = 0
    with open(f, "r+b") as fh:
        fh.seek(ini)
        async for parte in req.stream():
            fh.write(parte)
            n += len(parte)
    return {"ok": True, "n": n}


def criar_episodio(ids, titulo, tirar_creditos=True, tirar_espera=False):
    jid = novo_id()
    (JOBS / jid).mkdir(parents=True)
    job = {"id": jid, "criado": time.time(), "titulo": titulo or f"Episódio ({len(ids)} vídeos)", "item": ids[0], "arquivo": "",
           "look": "docu", "destino": "playout", "usar_silencios": False, "etapa": "juntando", "canal": "Raíces", "chat": [],
           "cortes": [], "silencios": [], "partes_ids": ids, "tirar_creditos": tirar_creditos, "tirar_espera": tirar_espera}
    gravar_job(job)
    fila.put(("episodio", jid))
    return job


@app.post("/episodio")
async def episodio(req: Request):
    f = await req.form()
    ids = [x for x in (f.get("ids") or "").split(",") if x and ler_item(x)]
    if len(ids) < 2:
        return RedirectResponse("/#biblioteca", 303)
    job = criar_episodio(ids, (f.get("titulo") or "").strip(), bool(f.get("creditos")), bool(f.get("espera")))
    return RedirectResponse(f"/editor/{job['id']}", 303)


@app.post("/importar-varios")
async def importar_varios(req: Request):
    """11/12 (Kennedy): varios arquivos de uma vez (ja enviados em pedacos por /api/envio). destino=episodio junta todos."""
    d = await req.json()
    ids = []
    for e in d.get("envios") or []:
        up = UPL / re.sub(r"[^a-f0-9]", "", str(e.get("id") or ""))[:32]
        if not up.is_file():
            continue
        lid = novo_id()
        pasta = BIB / lid
        pasta.mkdir(parents=True)
        nome = str(e.get("nome") or "video.mp4")
        dest = pasta / f"video{(Path(nome).suffix.lower() or '.mp4')[:6]}"
        shutil.move(str(up), dest)
        gravar_item({"id": lid, "criado": time.time(), "titulo": Path(nome).stem or lid, "link": "", "idioma_pedido": d.get("idioma") or "",
                     "canal": d.get("canal") or "Raíces", "etapa": "fila", "legendas": [], "arquivo": str(dest),
                     "editar_depois": d.get("destino") == "editar", "pedido": "", "usuario": usuario(req)})
        enfileirar(("baixar", lid))
        ids.append(lid)
        time.sleep(0.01)   # ids em ordem (novo_id usa o horario)
    if d.get("destino") == "episodio" and len(ids) >= 2:
        job = criar_episodio(ids, (d.get("titulo") or "").strip(), True, False)
        return {"ir": f"/editor/{job['id']}"}
    return {"ir": "/#biblioteca"}


@app.post("/biblioteca/{lid}/editar")
def bib_editar(lid: str, versao: int = Form(0)):
    it = ler_item(lid)
    if not it or it["etapa"] == "erro" and not it.get("versoes"):
        return RedirectResponse("/", 303)
    v = it["versoes"][min(versao, len(it["versoes"]) - 1)]
    # 01/12: clique repetido NÃO cria outro projeto (cada um refazia a análise inteira): abre o que já existe desse vídeo
    for j in lista_jobs():
        if j.get("item") == it["id"] and j.get("arquivo") == v["arquivo"] and j.get("etapa") != "erro":
            return RedirectResponse(f"/editor/{j['id']}", 303)
    job = criar_job_de_item(it, v["arquivo"], f"{it['titulo']}" + ("" if versao == 0 else f" · {v['nome']}"))
    return RedirectResponse(f"/editor/{job['id']}", 303)


@app.post("/biblioteca/{lid}/traduzir")
def bib_traduzir(req: Request, lid: str, para: str = Form(...), queimar: str = Form(""), oque: str = Form(""),
                 posicao: str = Form("baixo"), provedor: str = Form("gratis"), confirmo: str = Form("")):
    if oque in ("audio", "ambos"):
        if provedor not in ("piper", "gratis") and not confirmo:
            return RedirectResponse("/#biblioteca", 303)
        enfileirar(("pacote", lid, para, oque, provedor, posicao if posicao in P.POSICOES else "baixo", usuario(req)))
    else:
        enfileirar(("traduzir", lid, para, bool(queimar) or oque == "legenda", posicao if posicao in P.POSICOES else "baixo"))
    return RedirectResponse("/#biblioteca", 303)


@app.post("/api/biblioteca/{lid}/estimar")
async def bib_estimar(req: Request, lid: str):
    d = await req.json()
    it = ler_item(lid)
    para, prov = d.get("para"), d.get("provedor")
    if prov == "ia":
        if not cfg_usuario(usuario(req)).get("eleven_chave"):
            return {"erro": "Cadastre a sua chave da ElevenLabs em Configurações para dublar com IA."}
        e = I.estimar_dublagem_ia(it.get("duracao", 0))
        e["base"] = "cobrança por minuto de vídeo"
        return e
    if prov == "eleven":
        cfg = cfg_usuario(usuario(req))
        if not (cfg.get("eleven_chave") and cfg.get("eleven_voz")):
            return {"erro": "Configure a sua chave e a voz da ElevenLabs em Configurações."}
    leg = {l["idioma"]: l for l in it.get("legendas", [])}
    if para in leg:
        cues = P.ler_srt(BIB / lid / leg[para]["arquivo"])
        base = "legenda pronta"
    else:
        # sem legenda ainda: estima pela duração (~14 caracteres por segundo de fala) [A VALIDAR]
        cues = [(0, 0, "x" * int(it.get("duracao", 0) * 14))]
        base = "estimativa pela duração; o número exato sai depois da tradução"
    e = I.estimar(cues, "piper" if prov == "piper" else "eleven", cfg_usuario(usuario(req)).get("eleven_modelo") or "eleven_multilingual_v2")
    e["base"] = base
    return e


@app.post("/biblioteca/{lid}/dublar")
def bib_dublar(req: Request, lid: str, para: str = Form(...), provedor: str = Form("piper"), confirmo: str = Form("")):
    if provedor != "piper" and not confirmo:
        return RedirectResponse("/#biblioteca", 303)
    enfileirar(("dublar", lid, para, provedor, usuario(req)))
    return RedirectResponse("/#biblioteca", 303)


@app.post("/apagar-tudo")
def apagar_tudo(confirma: str = Form("")):
    """01/12 (Kennedy): recomeçar do zero — apaga biblioteca, projetos e envios (logins, chaves e vozes ficam)."""
    if confirma.strip().upper() != "APAGAR":
        return RedirectResponse("/?erro=apagar", 303)
    for f in (fila, fila_rapida):
        try:
            while True:
                f.get_nowait()
        except queue.Empty:
            pass
    for pasta in (BIB, JOBS, UPL, DADOS / "tmp"):  # + caches temporários (downloads e renders pela metade)
        if not pasta.is_dir():
            continue
        for x in pasta.iterdir():
            shutil.rmtree(x, ignore_errors=True) if x.is_dir() else x.unlink(missing_ok=True)
    for pid in os.listdir("/proc"):  # para o que estiver renderizando (a imagem slim não tem pkill)
        try:
            if pid.isdigit() and b"ffmpeg" in open(f"/proc/{pid}/cmdline", "rb").read().split(b"\0")[0]:
                os.kill(int(pid), 15)
        except (OSError, IndexError):
            pass
    return RedirectResponse("/?apagado=1", 303)


@app.post("/biblioteca/{lid}/apagar")
def bib_apagar(lid: str):
    p = (BIB / lid).resolve()
    if BIB.resolve() in p.parents and p.is_dir():
        shutil.rmtree(p)
    return RedirectResponse("/#biblioteca", 303)


@app.get("/vinheta.mp4")
def vinheta_arquivo():
    return FileResponse(VINHETA) if VINHETA.exists() else JSONResponse({}, 404)


@app.get("/biblioteca/{lid}/arquivo/{nome:path}")
def bib_arquivo(lid: str, nome: str):
    return _servir(BIB / lid, nome)


def _servir(pasta: Path, nome: str):
    pasta = pasta.resolve()
    alvo = (pasta / nome).resolve()
    if pasta not in alvo.parents or not alvo.is_file():
        return JSONResponse({"erro": "não encontrado"}, 404)
    baixa = alvo.suffix in (".edl", ".srt", ".xml", ".zip") or alvo.name.startswith("rigel_final")
    if alvo.suffix.lower() in VIDEO_EXT and not baixa:  # o título do trabalho vai junto (o Órion Lite usa como nome na biblioteca)
        import urllib.parse
        tit = _titulo_video(pasta, alvo)
        return FileResponse(alvo, headers={"Content-Disposition": "inline; filename*=UTF-8''" + urllib.parse.quote(tit + alvo.suffix.lower(), safe="")})
    return FileResponse(alvo, filename=alvo.name if baixa else None)


# ---------------------------------------------------------------- enviar ao playout (07/12, Kennedy)
# O vídeo pronto ganha um link público que vence em ENVIO_DIAS. O Órion Lite baixa direto por ele para a biblioteca
# (campo "▶ YouTube" / link, ou aberto pelo próprio Rigel com #importar=), sem passar pelo celular.
VIDEO_EXT = (".mp4", ".mov", ".mkv")


def _titulo_video(pasta: Path, alvo: Path):
    meta = _ler(pasta / "job.json") or _ler(pasta / "item.json") or {}
    titulo = (meta.get("titulo") or "").strip()
    vs = meta.get("versoes") or []
    i = next((i for i, v in enumerate(vs) if Path(v.get("arquivo") or "").name == alvo.name), 0)
    if i > 0 and vs[i].get("nome"):  # versão nova (legendado, dublado): o nome vai junto, ex. "Título · Legendado Português"
        titulo = f"{titulo} · {vs[i]['nome']}"
    return re.sub(r"[\x00-\x1f/\\?#]+", " ", titulo).strip()[:90] or alvo.stem


@app.post("/api/playout-link")
async def playout_link(req: Request):
    import urllib.parse
    d = await req.json()
    tipo, oid, nome = d.get("tipo"), re.sub(r"[^A-Za-z0-9_-]", "", str(d.get("id") or ""))[:64], str(d.get("arquivo") or "")
    raiz = {"job": JOBS, "bib": BIB}.get(tipo)
    if not raiz or not oid:
        return JSONResponse({"erro": "pedido inválido"}, 400)
    pasta = (raiz / oid).resolve()
    alvo = (pasta / nome).resolve()
    if pasta not in alvo.parents or not alvo.is_file() or alvo.suffix.lower() not in VIDEO_EXT:
        return JSONResponse({"erro": "vídeo não encontrado"}, 404)
    titulo = _titulo_video(pasta, alvo)
    tok = envio_ass.dumps(str(alvo.relative_to(DADOS.resolve())))
    return {"caminho": f"/playout/{tok}/{urllib.parse.quote(titulo, safe='')}{alvo.suffix.lower()}", "dias": ENVIO_DIAS,
            "titulo": titulo, "mb": round(alvo.stat().st_size / 1e6)}


@app.get("/playout/{tok}/{nome}")
def playout_arquivo(tok: str, nome: str):
    try:
        rel = envio_ass.loads(tok, max_age=ENVIO_DIAS * 86400)
    except BadSignature:  # inclui o link vencido
        return JSONResponse({"erro": "link vencido ou inválido; gere outro no Rigel"}, 404)
    raiz = DADOS.resolve()
    alvo = (raiz / str(rel)).resolve()
    if raiz not in alvo.parents or not alvo.is_file():
        return JSONResponse({"erro": "o vídeo foi apagado do Rigel"}, 404)
    return FileResponse(alvo, media_type="video/mp4" if alvo.suffix == ".mp4" else None)


# ---------------------------------------------------------------- editor (API)
def _estado(job):
    j = {k: v for k, v in job.items() if k not in ("historico",)}
    j["pode_desfazer"] = bool(job.get("historico"))
    return j


@app.get("/api/job/{jid}")
def api_job(jid: str):
    j = ler_job(jid)
    return _estado(j) if j else JSONResponse({"erro": "não encontrado"}, 404)


@app.post("/api/job/{jid}/corte")
async def api_corte(jid: str, req: Request):
    d = await req.json()
    TRAVA.acquire()
    try:
        return _api_corte(jid, d)
    finally:
        TRAVA.release()


def _api_corte(jid, d):
    job = ler_job(jid)
    C._guardar(job)
    for c in job.setdefault("cortes", []):
        if c["id"] == d.get("id"):
            c["ativo"] = bool(d.get("ativo"))
    for k in ("usar_silencios", "look", "destino"):
        if k in d:
            job[k] = d[k]
    gravar_job(job)
    return _estado(job)


@app.post("/api/job/{jid}/mensagem")
async def api_mensagem(jid: str, req: Request):
    d = await req.json()
    texto, modo = (d.get("texto") or "").strip()[:2000], d.get("modo", "rapido")
    job = ler_job(jid)
    if not texto or not job or not job.get("midia"):
        return _estado(job)
    job.setdefault("chat", []).append({"de": "voce", "modo": modo, "texto": texto})
    job.setdefault("cortes", []); job.setdefault("silencios", [])  # projeto ainda em análise
    acao, uso = None, None
    tr = _ler(JOBS / jid / "transcricao.json") or {}
    job["palavras"] = tr.get("palavras", [])
    cfg = cfg_usuario(usuario(req))
    try:
        if modo == "ia":
            resp, acao, uso = IA.conversar(job, cfg, texto)
        else:
            resp, acao = C.executar(job, texto)
            # 07/12 (Kennedy: "se eu não puder dar um comando assim, não é um editor"): não entendeu e tem chave → a IA resolve
            if resp.startswith("Não entendi") and cfg.get("ia_chave"):
                resp, acao, uso = IA.conversar(job, cfg, texto)
                job["chat"][-1]["modo"] = modo = "ia"
        job.pop("palavras", None)
    except Exception as e:
        job.pop("palavras", None)
        resp = f"⚠ {e}"
    job["chat"].append({"de": "rigel", "modo": modo, "texto": resp, "uso": uso})
    del job["chat"][:-80]
    with TRAVA:   # junta só o que a conversa mexe com o estado mais novo (o render pode ter andado)
        novo = ler_job(jid)
        for k in ("cortes", "usar_silencios", "look", "destino", "historico", "chat", "vinheta"):
            if k in job:
                novo[k] = job[k]
        if isinstance(acao, tuple) and acao[0] == "resumo":  # 07/12: corte com os pontos importantes → projeto novo e render
            nj = criar_resumo(novo, *acao[1:])
            novo["chat"][-1]["texto"] += f"\nAcompanhe aqui: /editor/{nj['id']}"
            acao = None
        if isinstance(acao, tuple) and novo.get("item"):  # 01/12: legenda/dublagem pedida no chat do editor
            if acao[0] == "legendar":
                enfileirar(("traduzir", novo["item"], acao[1], True, acao[2]))
            elif acao[0] == "dublar" and acao[4] == "gratis":
                enfileirar(("pacote", novo["item"], acao[1], acao[3], "gratis", acao[2], usuario(req)))
            elif acao[0] == "dublar":
                if cfg_usuario(usuario(req)).get("eleven_chave"):
                    enfileirar(("pacote", novo["item"], acao[1], acao[3], "ia", acao[2], usuario(req)))
                else:
                    novo["chat"][-1]["texto"] = "Para a dublagem IA, cadastre antes a sua chave da ElevenLabs em Configurações (menu do topo). Nada foi cobrado."
        if acao == "renderizar" and novo["etapa"] not in ("fila", "renderizando"):
            novo["etapa"] = "fila"
            fila.put(("renderizar", jid))
        gravar_job(novo)
    return _estado(novo)


@app.post("/api/job/{jid}/renderizar")
def api_render(jid: str):
    job = ler_job(jid)
    if job and job.get("midia") and job["etapa"] not in ("fila", "renderizando"):
        job["etapa"] = "fila"; job.pop("erro", None); gravar_job(job)
        fila.put(("renderizar", jid))
    return _estado(job)


@app.post("/api/job/{jid}/clipes")
def api_clipes(jid: str):
    job = ler_job(jid)
    if job and job.get("segmentos") and job.get("clipes") not in ("gerando", "fila"):
        job["clipes"] = "fila"; gravar_job(job)
        fila.put(("clipes", jid))
    return _estado(job)


@app.get("/job/{jid}/arquivo/{nome:path}")
def job_arquivo(jid: str, nome: str):
    return _servir(JOBS / jid, nome)


@app.get("/job/{jid}/original")
def job_original(jid: str, baixar: int = 0):
    job = ler_job(jid)
    if not job:
        return JSONResponse({}, 404)
    if not baixar and job.get("previa") and (JOBS / jid / job["previa"]).exists():  # formato que o navegador não toca
        return FileResponse(JOBS / jid / job["previa"])
    return FileResponse(job["arquivo"], filename=Path(job["arquivo"]).name if baixar else None)


@app.post("/job/{jid}/apagar")
def job_apagar(jid: str):
    p = (JOBS / jid).resolve()
    if JOBS.resolve() in p.parents and p.is_dir():
        shutil.rmtree(p)
    return RedirectResponse("/", 303)
