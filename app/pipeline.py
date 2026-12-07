"""Rigel Edit Pro — pipeline de edição (modo automático).

Etapas: baixar/receber -> analisar (ffprobe, áudio, Whisper, chamadas, silêncios, tela final)
-> revisão (o Kennedy aprova os cortes) -> renderizar (cortes, punch-in, voz, cor, loudness)
-> entregar (MP4 + EDL para o DaVinci).
"""
import json, os, re, subprocess, unicodedata, shutil, math
from pathlib import Path

from frases import CHAMADAS

FPS = 25                       # padrão playout Órion
SR = 48000
CHUNK = SR // FPS              # 1920 amostras = 1 quadro de vídeo (sincronia exata nos cortes)
FRAME = 1.0 / FPS


# ---------------------------------------------------------------- utilidades
def run(cmd, **kw):
    r = subprocess.run(cmd, capture_output=True, text=True, **kw)
    if r.returncode != 0:
        raise RuntimeError(f"{cmd[0]} falhou: {r.stderr[-1500:]}")
    return r


def sem_acento(s):
    return "".join(c for c in unicodedata.normalize("NFD", s.lower()) if unicodedata.category(c) != "Mn")


def snap(t):
    return round(t * FPS) / FPS


def tc(seg, fps):
    f = int(round(seg * fps))
    return f"{f // (3600*fps):02d}:{f // (60*fps) % 60:02d}:{f // fps % 60:02d}:{f % fps:02d}"


def mmss(t):
    return f"{int(t // 60):02d}:{t % 60:04.1f}"


# ---------------------------------------------------------------- entrada
VIDEO_EXT = (".mp4", ".mkv", ".webm", ".mov", ".m4v")
CLIENTES_YT = ["default", "tv,web_safari", "mweb", "android_vr", "web_embedded", "ios"]
COOKIES_YT = Path(os.environ.get("RIGEL_DADOS", "/dados")) / "youtube-cookies.txt"


def baixar(link, pasta: Path, idioma=""):
    """YouTube e demais sites do yt-dlp, ou Google Drive (gdown).
    idioma: 'pt', 'es', 'en'… tenta a faixa de áudio nesse idioma e baixa a legenda dele se existir.
    Retorna dict com arquivo, titulo, duracao, idioma_audio, legendas[]."""
    pasta.mkdir(parents=True, exist_ok=True)
    if "drive.google.com" in link:
        import gdown
        out = gdown.download(link, str(pasta / "video"), quiet=True, fuzzy=True)
        if not out:
            raise RuntimeError("Não consegui baixar do Drive. O arquivo está compartilhado como 'qualquer pessoa com o link'?")
        return {"arquivo": out, "titulo": Path(out).stem, "legendas": [], "idioma_audio": None}
    v = "bv*[vcodec^=avc1][height<=1080]"
    fmt = f"{v}+ba[language^={idioma}]/{v}+ba/bv*[height<=1080]+ba/b" if idioma else f"{v}+ba/bv*[height<=1080]+ba/b"
    base = ["yt-dlp", "-f", fmt, "--merge-output-format", "mp4", "--no-playlist", "--write-info-json",
            "--write-thumbnail", "--convert-thumbnails", "jpg", "-o", str(pasta / "video.%(ext)s")]
    if idioma:
        base += ["--write-subs", "--write-auto-subs", "--sub-langs", f"{idioma},{idioma}-*,{idioma}.*",
                 "--convert-subs", "srt"]
    # Mesma estratégia do Órion Lite: gerador de PO Token (127.0.0.1:4416, entra sozinho) + vários clientes do
    # YouTube; os cookies da conta (Configurações) entram por último, porque misturar com o PO Token às vezes atrapalha.
    # IPv6 do servidor (o YouTube costuma barrar o IPv4 de data center); ligado pelo consertar-youtube.sh
    if os.environ.get("RIGEL_YT_IPV6") == "1":
        base += ["-6"]
    tentativas = [(c, False) for c in CLIENTES_YT]
    if COOKIES_YT.exists():
        tentativas += [("default", True), ("tv,web_safari", True), ("mweb", True)]
    ultimo = ""
    for cliente, com_cookies in tentativas:
        cmd = list(base)
        if cliente != "default":
            cmd += ["--extractor-args", "youtube:player_client=" + cliente]
        if com_cookies:
            cmd += ["--cookies", str(COOKIES_YT)]
        r = subprocess.run(cmd + [link], capture_output=True, text=True, timeout=3 * 3600)
        if any(p.suffix in VIDEO_EXT for p in pasta.glob("video.*")):
            break
        erros = [l for l in r.stderr.splitlines() if "ERROR" in l]
        ultimo = (erros[-1] if erros else r.stderr.strip()[-300:]).replace("ERROR: ", "")
        if "Private video" in ultimo or ("not available" in ultimo and "format" not in ultimo) or "copyright" in ultimo.lower():
            break
    if not any(p.suffix in VIDEO_EXT for p in pasta.glob("video.*")):
        if "not a bot" in ultimo or "Sign in" in ultimo:
            raise RuntimeError("O YouTube barrou este servidor (anti-robô), mesmo com o gerador de PO Token e 7 caminhos diferentes. "
                               + ("Os cookies enviados também não passaram: envie cookies novos em Configurações. "
                                  if COOKIES_YT.exists() else
                                  "Resolva uma vez: envie os cookies da sua conta do YouTube em Configurações e tente de novo. ")
                               + "Enquanto isso, o Drive ou o envio do arquivo sempre funcionam.")
        if "Private video" in ultimo:
            raise RuntimeError("O vídeo é privado. No YouTube Studio, deixe como “Não listado” para baixar.")
        raise RuntimeError(ultimo[:300] or "O YouTube não entregou o vídeo.")
    arqs = [p for p in pasta.glob("video.*") if p.suffix in VIDEO_EXT]
    if not arqs:
        raise RuntimeError("Download não gerou arquivo de vídeo.")
    info = {}
    if (pasta / "video.info.json").exists():
        info = json.loads((pasta / "video.info.json").read_text())
        (pasta / "video.info.json").unlink()
    aud = None
    for f in info.get("requested_formats") or []:
        if f.get("acodec") not in (None, "none"):
            aud = f.get("language")
    legendas = []
    for s in pasta.glob("video.*.srt"):
        lang = s.name.split(".")[1]
        auto = lang not in (info.get("subtitles") or {})
        legendas.append({"idioma": lang.split("-")[0], "arquivo": s.name, "tipo": "automática" if auto else "original"})
    return {"arquivo": str(arqs[0]), "titulo": info.get("title") or link, "legendas": legendas,
            "idioma_audio": aud or info.get("language"), "canal_origem": info.get("channel") or info.get("uploader"),
            "plataforma": info.get("extractor_key")}


def tira_de_quadros(arq, duracao, destino, n=48):
    """Uma imagem com n quadros lado a lado para a timeline."""
    run(["ffmpeg", "-y", "-v", "error", "-i", str(arq), "-vf",
         f"fps={n}/{max(duracao, 1):.3f},scale=192:108:force_original_aspect_ratio=increase,crop=192:108,tile={n}x1",
         "-frames:v", "1", "-q:v", "5", str(destino)])


def forma_de_onda(arq, destino):
    run(["ffmpeg", "-y", "-v", "error", "-i", str(arq), "-filter_complex",
         "aformat=channel_layouts=mono,showwavespic=s=2400x160:colors=0xF6F3EC:scale=sqrt", "-frames:v", "1", str(destino)])


# ---------------------------------------------------------------- legenda padrão Netflix (01/12)
# Guia Netflix (Timed Text Style Guide): até 42 caracteres por linha (CJK: 16), no máximo 2 linhas, 5/6 s a 7 s na tela,
# velocidade de leitura até 17 caracteres/s (CJK: 7), 2 quadros de intervalo entre legendas, quebra de linha equilibrada
# (depois de pontuação; nunca deixando artigo/preposição no fim da 1ª linha; de preferência a 2ª linha maior).
NF_MIN, NF_MAX, NF_GAP = 5 / 6, 7.0, 2 / 24
_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af\uf900-\ufaff]")
_FRACAS = set("a o as os um uma uns umas de do da dos das no na nos nas em ao à e ou para por com sem que se "
              "the a an of to in on at for and or with from by el la los las un una del al y en con por le les des du et "
              "à au aux pour sur der die das den dem ein eine und zu mit von il lo gli di del della e per".split())


def _cjk(txt):
    return bool(_CJK.search(txt or ""))


def _lim(txt):
    return 16 if _cjk(txt) else 42


def quebrar_linhas(txt):
    """Divide em até 2 linhas no padrão Netflix (texto já do tamanho de uma legenda)."""
    txt = re.sub(r"\s+", " ", (txt or "").replace("\n", " ")).strip()
    m = _lim(txt)
    if len(txt) <= m:
        return txt
    if _cjk(txt) and " " not in txt:
        meio = (len(txt) + 1) // 2
        for d in range(0, meio):  # prefere quebrar depois de pontuação perto do meio
            for k in (meio - d, meio + d):
                if 0 < k < len(txt) and txt[k - 1] in "、。，！？" and k <= m and len(txt) - k <= m:
                    return txt[:k] + "\n" + txt[k:]
        return txt[:meio] + "\n" + txt[meio:]
    pal = txt.split(" ")
    melhor, nota = None, None
    for k in range(1, len(pal)):
        l1, l2 = " ".join(pal[:k]), " ".join(pal[k:])
        n = abs(len(l1) - len(l2))
        n += 0 if (len(l1) <= m and len(l2) <= m) else 1000 + max(len(l1), len(l2))
        if re.search(r"[,;:.!?…]$", l1):
            n -= 12
        if pal[k - 1].lower().strip(",.") in _FRACAS:
            n += 25
        if len(l1) > len(l2):
            n += 3  # pirâmide: a de baixo maior
        if nota is None or n < nota:
            melhor, nota = l1 + "\n" + l2, n
    return melhor


def _dividir(a, b, txt):
    """Legenda maior que 2 linhas (ex.: tradução mais longa): divide em duas, com o tempo proporcional ao texto."""
    txt = re.sub(r"\s+", " ", txt.replace("\n", " ")).strip()
    if len(txt) <= 2 * _lim(txt):
        return [(a, b, txt)]
    meio = len(txt) // 2
    cortes = [k for k in range(1, len(txt)) if txt[k - 1] in ".!?;:,，。、" and (" " not in txt or txt[k:k + 1] in (" ", ""))] \
        or [k for k in range(1, len(txt)) if txt[k] == " "] or [meio]
    k = min(cortes, key=lambda x: abs(x - meio))
    t1, t2 = txt[:k].strip(), txt[k:].strip()
    tm = a + (b - a) * len(t1) / max(1, len(t1) + len(t2))
    return _dividir(a, tm - NF_GAP / 2, t1) + _dividir(tm + NF_GAP / 2, b, t2)


def ajustar_tempos(cues):
    """Tempo mínimo/máximo, velocidade de leitura e intervalo de 2 quadros entre legendas."""
    out = []
    for i, (a, b, txt) in enumerate(cues):
        cps = 7 if _cjk(txt) else 17
        prox = cues[i + 1][0] if i + 1 < len(cues) else a + 60
        fim = max(b, a + NF_MIN, a + len(txt.replace("\n", "")) / cps)
        fim = min(fim, a + NF_MAX, prox - NF_GAP)
        out.append((a, max(fim, a + 0.3), txt))
    return out


def srt_de_palavras(palavras, destino, max_chars=42, max_dur=NF_MAX):
    """Legenda SRT das palavras do Whisper, no padrão Netflix."""
    cues, atual = [], []
    lim = 2 * (16 if any(_cjk(p["w"]) for p in palavras[:50]) else max_chars)
    sep = "" if lim == 32 else " "
    txt = lambda L: sep.join(p["w"].strip() for p in L)

    def fecha():
        if atual:
            cues.append((atual[0]["t0"], atual[-1]["t1"], txt(atual)))
            atual.clear()
    for p in palavras:
        if atual and (p["t0"] - atual[-1]["t1"] > 0.5 or p["t1"] - atual[0]["t0"] > max_dur
                      or len(txt(atual + [p])) > lim):
            fecha()
        atual.append(p)
        w = p["w"].strip()
        if re.search(r"[.!?…。！？]$", w) or (re.search(r"[,;:，、]$", w) and len(txt(atual)) > lim * 0.6):
            fecha()
    fecha()
    cues = ajustar_tempos(cues)
    escrever_srt(cues, destino)
    return cues


def _srt_tc(t):
    ms = int(round(t * 1000))
    return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"


def escrever_srt(cues, destino):
    # toda legenda gravada passa pelo padrão Netflix (inclusive as traduzidas, que mudam de tamanho)
    cues = ajustar_tempos([c for (a, b, t) in cues for c in _dividir(a, b, t)])
    linhas = []
    for i, (a, b, txt) in enumerate(cues, 1):
        q = quebrar_linhas(txt)
        if re.search(r"[\u0590-\u08ff]", q):  # árabe/hebraico: marca a linha como direita-para-esquerda (pontuação no lado certo)
            q = "\n".join("\u200f" + l for l in q.split("\n"))
        linhas += [str(i), f"{_srt_tc(a)} --> {_srt_tc(b)}", q, ""]
    Path(destino).write_text("\n".join(linhas), encoding="utf-8")


def ler_srt(caminho):
    cues = []
    blocos = re.split(r"\n\s*\n", Path(caminho).read_text(encoding="utf-8", errors="ignore").replace("\r", ""))
    for b in blocos:
        m = re.search(r"(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*(\d+):(\d+):(\d+)[,.](\d+)", b)
        if not m:
            continue
        g = [int(x) for x in m.groups()]
        a = g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 1000
        z = g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 1000
        txt = " ".join(l for l in b[m.end():].strip().splitlines() if l.strip())
        txt = re.sub(r"<[^>]+>", "", txt)
        if txt and (not cues or cues[-1][2] != txt):   # legendas automáticas repetem linhas
            cues.append((a, z, txt))
    return cues


def analisar_midia(arq):
    r = run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(arq)])
    d = json.loads(r.stdout)
    v = next((s for s in d["streams"] if s["codec_type"] == "video"), None)
    a = next((s for s in d["streams"] if s["codec_type"] == "audio"), None)
    if not v or not a:
        raise RuntimeError("O arquivo precisa ter vídeo e áudio.")
    num, den = (v.get("r_frame_rate") or "25/1").split("/")
    return {
        "duracao": float(d["format"]["duration"]),
        "largura": v["width"], "altura": v["height"],
        "fps": round(float(num) / float(den or 1), 3),
        "vcodec": v.get("codec_name", ""), "acodec": a.get("codec_name", ""), "formato": d["format"].get("format_name", ""),
    }


def navegador_toca(m):
    """O navegador toca este arquivo direto? (H.264/AAC/MP3 em MP4/MOV). Senão, o Rigel faz uma prévia leve."""
    return m.get("vcodec") == "h264" and m.get("acodec") in ("aac", "mp3") and "mp4" in (m.get("formato") or "")


def previa_navegador(arq, destino: Path):
    """Prévia leve para assistir no editor (720p H.264, rápida); o render final usa sempre o original."""
    run(["nice", "-n", "5", "ffmpeg", "-nostdin", "-y", "-v", "error", "-i", str(arq), "-vf", "scale=-2:'min(720,ih)'",
         "-c:v", "libx264", "-preset", "ultrafast", "-crf", "28", "-g", "50", "-c:a", "aac", "-b:a", "128k",
         "-ac", "2", "-movflags", "+faststart", str(destino)])
    return destino


# ---------------------------------------------------------------- transcrição
def ncpu():
    """04/12: núcleos que o container PODE usar (cota do docker), não os do servidor: 4 threads numa cota de 2 deixavam
    a transcrição e a dublagem mais lentas."""
    return _nucleos()


def transcrever(arq, pasta: Path, modelo="small", idioma=None, progresso=None, duracao=0):
    """Whisper local (faster-whisper) com tempo por palavra. Cache em transcricao.json."""
    cache = pasta / "transcricao.json"
    if cache.exists():
        return json.loads(cache.read_text())
    wav = pasta / "audio16k.wav"
    run(["ffmpeg", "-y", "-v", "error", "-i", str(arq), "-vn", "-ac", "1", "-ar", "16000", str(wav)])
    from faster_whisper import WhisperModel
    # 01/12: todos os núcleos e, se a versão tiver, transcrição em lotes (bem mais rápida em CPU)
    m = WhisperModel(modelo, device="cpu", compute_type="int8", cpu_threads=ncpu())
    try:
        from faster_whisper import BatchedInferencePipeline
        segs, info = BatchedInferencePipeline(model=m).transcribe(str(wav), language=idioma or None, word_timestamps=True,
                                                                   vad_filter=True, batch_size=8)
    except ImportError:
        segs, info = m.transcribe(str(wav), language=idioma or None, word_timestamps=True, vad_filter=True)
    palavras = []
    for s in segs:
        if progresso and duracao:
            progresso(min(99, s.end / duracao * 100))
        for w in s.words or []:
            palavras.append({"t0": round(w.start, 3), "t1": round(w.end, 3), "w": w.word.strip()})
    out = {"idioma": info.language, "palavras": palavras}
    cache.write_text(json.dumps(out, ensure_ascii=False))
    wav.unlink(missing_ok=True)
    return out


# ---------------------------------------------------------------- detecção
def _frase_inteira(pal, i0, i1):
    """Expande o trecho achado até o começo/fim da frase (pontuação ou pausa > 0,7 s)."""
    while i0 > 0:
        ant = pal[i0 - 1]
        if re.search(r"[.!?]$", ant["w"]) or pal[i0]["t0"] - ant["t1"] > 0.7 or pal[i1]["t1"] - ant["t0"] > 12:
            break
        i0 -= 1
    while i1 < len(pal) - 1:
        if re.search(r"[.!?]$", pal[i1]["w"]) or pal[i1 + 1]["t0"] - pal[i1]["t1"] > 0.7 or pal[i1 + 1]["t1"] - pal[i0]["t0"] > 12:
            break
        i1 += 1
    return i0, i1


def achar_chamadas(transc):
    pal = transc["palavras"]
    if not pal:
        return []
    # texto normalizado com mapa caractere -> índice da palavra
    texto, mapa = "", []
    for i, p in enumerate(pal):
        tok = re.sub(r"[^a-z0-9 \-]", "", sem_acento(p["w"]))
        texto += tok + " "
        mapa += [i] * (len(tok) + 1)
    achados = []
    for tipo, pads in CHAMADAS.items():
        for pad in pads:
            for m in re.finditer(r"\b" + pad, texto):
                i0, i1 = mapa[m.start()], mapa[min(m.end(), len(mapa)) - 1]
                i0, i1 = _frase_inteira(pal, i0, i1)
                achados.append([i0, i1, tipo])
    # junta sobreposições
    achados.sort()
    juntos = []
    for a in achados:
        if juntos and a[0] <= juntos[-1][1] + 1:
            juntos[-1][1] = max(juntos[-1][1], a[1])
        else:
            juntos.append(a)
    cortes = []
    for i0, i1, tipo in juntos:
        t0 = max(0.0, pal[i0]["t0"] - 0.08)
        t1 = pal[i1]["t1"] + 0.12
        cortes.append({"tipo": "chamada", "categoria": tipo, "t0": t0, "t1": t1,
                       "texto": " ".join(p["w"] for p in pal[i0:i1 + 1]), "ativo": True})
    return cortes


def achar_silencios(arq, duracao, ruido="-35dB", minimo=0.8, respiro=0.15):
    r = subprocess.run(["ffmpeg", "-v", "info", "-i", str(arq), "-vn", "-af",
                        f"silencedetect=noise={ruido}:d={minimo}", "-f", "null", "-"],
                       capture_output=True, text=True)
    ini = [float(x) for x in re.findall(r"silence_start: ([\d.]+)", r.stderr)]
    fim = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", r.stderr)]
    out = []
    for a, b in zip(ini, fim):
        if a < 0.5 or b > duracao - 0.5:       # começo/fim tratados à parte
            continue
        a2, b2 = a + respiro, b - respiro
        if b2 - a2 >= 0.3:
            out.append({"tipo": "silencio", "t0": a2, "t1": b2, "ativo": True})
    return out


def sugerir_tela_final(transc, duracao):
    pal = transc["palavras"]
    if not pal:
        return None
    fim_fala = pal[-1]["t1"]
    if duracao - fim_fala > 4:
        return {"tipo": "tela_final", "t0": fim_fala + 0.6, "t1": duracao,
                "texto": f"Sem fala nos últimos {duracao - fim_fala:.0f} s (provável tela final do YouTube)", "ativo": True}
    return None


def quadro(arq, t, destino):
    run(["ffmpeg", "-y", "-v", "error", "-ss", f"{max(0, t):.2f}", "-i", str(arq), "-frames:v", "1",
         "-vf", "scale=480:-2", "-q:v", "4", str(destino)])


# ---------------------------------------------------------------- render
LOOKS = {
    # [A VALIDAR] aprovar com quadro antes/depois
    # 01/12: mesmo tom quente, feito direto em YUV (o colorbalance convertia cada quadro para RGB: 2,4x mais lento, medido)
    "docu": "eq=contrast=1.08:saturation=0.94:gamma=0.98,"
            "lutyuv=u='clip(val-2,0,255)':v='clip(val+2,0,255)',vignette=angle=PI/5:eval=init",
    "neutro": "eq=contrast=1.02:saturation=1.0",
    "original": "null",
}

LOUDNESS = {"playout": -23, "youtube": -14}


def mantidos(cortes, duracao):
    """Complemento dos cortes ativos, alinhado a quadros de 25 fps."""
    ativos = sorted((snap(c["t0"]), snap(c["t1"]), c["tipo"]) for c in cortes if c.get("ativo"))
    segs, pos, tipo_ant = [], 0.0, None
    for a, b, tipo in ativos:
        if b <= pos:
            continue
        if a - pos >= (0.6 if tipo_ant else FRAME * 2):   # sobra minúscula entre dois cortes também sai
            segs.append({"t0": pos, "t1": a, "apos": tipo_ant})
        pos = max(pos, b)
        tipo_ant = tipo
    if snap(duracao) - pos >= FRAME * 2:
        segs.append({"t0": pos, "t1": snap(duracao), "apos": tipo_ant})
    return segs


def plano_zoom(segs):
    """Alterna punch-in 110% a cada corte de chamada/manual (disfarça o salto). Tempo de saída."""
    out, t, zoom = [], 0.0, False
    for s in segs:
        if s["apos"] in ("chamada", "manual", "resumo"):
            zoom = not zoom
        dur = s["t1"] - s["t0"]
        if zoom:
            out.append((t, t + dur))
        t += dur
    return out, t


# realce para vídeo SD/fraco (comando "melhora a imagem"): limpa ruído na resolução original, amplia com lanczos e devolve nitidez
REALCE_ANTES = "hqdn3d=1.5:1.5:6:6,"
REALCE_DEPOIS = ",unsharp=5:5:0.8:3:3:0.4"


def _nucleos():
    # núcleos que o container pode usar de verdade (teto do docker), não os da máquina
    try:
        q, per = open("/sys/fs/cgroup/cpu.max").read().split()[:2]
        if q != "max":
            return max(1, int(round(int(q) / int(per))))
    except (OSError, ValueError):
        pass
    return max(1, os.cpu_count() or 1)


def duracao(arq):
    r = run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(arq)])
    return float(r.stdout.strip() or 0)


def abertura(arq, palavras, duracao):
    """07/12: acha a vinheta de abertura do PRÓPRIO vídeo. 1º: do começo até a primeira fala (se der 2 a 45 s);
    2º: primeira troca de cena forte entre 3 e 30 s. Devolve (t0, t1) ou None."""
    fala = next((p["t0"] for p in palavras if p["t0"] > 0.3), None)
    if fala and 2.0 <= fala <= 45:
        return (0.0, snap(max(1.5, fala - 0.15)))
    try:
        r = subprocess.run(["ffmpeg", "-nostdin", "-v", "info", "-t", "40", "-i", str(arq), "-an",
                            "-vf", "scale=320:-2,select='gt(scene,0.4)',showinfo", "-f", "null", "-"], capture_output=True, text=True, timeout=120)
        cenas = [float(x) for x in re.findall(r"pts_time:([\d.]+)", r.stderr)]
    except Exception:
        cenas = []
    c = next((t for t in cenas if 3 <= t <= 30), None)
    return (0.0, snap(c)) if c else None


def _vinheta(vin: Path, tmp: Path, lufs, trecho=None):
    """07/12: vinheta do canal no padrão do render (1080p25, estéreo 48 kHz, mesmo loudness). Devolve (vídeo, áudio wav, duração)."""
    r = run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(vin)])
    d = json.loads(r.stdout)
    total = (trecho[1] - trecho[0]) if trecho else float(d["format"]["duration"])
    n = max(1, int(round(total * FPS)))
    dur = n / FPS
    tem_audio = any(s["codec_type"] == "audio" for s in d["streams"])
    ss = ["-ss", f"{trecho[0]:.3f}"] if trecho else []  # trecho do próprio vídeo (vinheta de abertura dele)
    v = tmp / "vinheta.mp4"
    run(["ffmpeg", "-nostdin", "-y", "-v", "error", *ss, "-i", str(vin), "-frames:v", str(n), "-an",
         "-vf", "fps=25,scale=1920:1080:force_original_aspect_ratio=decrease,pad=1920:1080:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p",
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-g", "50", "-r", str(FPS), str(v)])
    a = tmp / "vinheta.wav"
    fonte = ([*ss, "-i", str(vin)], "[0:a]aresample=48000,aformat=channel_layouts=stereo,loudnorm=I=%d:TP=-1," % lufs) if tem_audio else \
        (["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"], "[0:a]")
    run(["ffmpeg", "-nostdin", "-y", "-v", "error", *fonte[0], "-filter_complex", f"{fonte[1]}apad,atrim=0:{dur:.4f}[a]",
         "-map", "[a]", "-ar", str(SR), "-ac", "2", str(a)])
    return v, a, dur


def renderizar(arq, pasta: Path, cortes, duracao, look="docu", destino="playout", progresso=None, realce=False, vinheta=None,
               vin_inicio=False, vin_fim=False, vin_trecho=None):
    """Render por trechos (01/12): cada trecho mantido é lido direto do ponto certo (os cortados nem são decodificados),
    vários trechos em paralelo, e o áudio numa passada só (sincronia e loudness do vídeo inteiro). Junta sem recodificar."""
    import concurrent.futures as cf, threading
    segs = mantidos(cortes, duracao)
    if not segs:
        raise RuntimeError("Nada sobrou depois dos cortes.")
    zooms, dur_final = plano_zoom(segs)
    tmp = pasta / "partes"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir()
    lufs = LOUDNESS.get(destino, -23)
    cor = LOOKS.get(look, "null")
    flags = "lanczos" if realce else "bicubic"
    antes, depois = (REALCE_ANTES, REALCE_DEPOIS) if realce else ("", "")
    # áudio: mesma seleção de antes (blocos de 1 quadro), sobre o arquivo inteiro (áudio é leve)
    asel = "+".join(f"between(t,{s['t0']:.3f},{s['t1'] - FRAME / 2:.3f})" for s in segs)
    (tmp / "audio.txt").write_text(
        f"[0:a]aresample={SR},aformat=channel_layouts=stereo,asetnsamples=n={CHUNK}:p=0,"
        f"aselect='{asel}',asetpts=N/SR/TB,"
        f"highpass=f=80,afftdn=nf=-25,acompressor=threshold=-18dB:ratio=3:attack=10:release=200,"
        f"loudnorm=I={lufs}:TP=-1:LRA=11[a]")
    audio = tmp / "audio.m4a"
    # vídeo: um trabalho por trecho; zoom só nos trechos que têm zoom (antes era calculado em todo quadro)
    pos, trab = 0.0, []
    for k, s in enumerate(segs):
        n = max(1, int(round((s["t1"] - s["t0"]) * FPS)))
        z = any(a <= pos + 1e-6 < b for a, b in zooms)
        vf = (f"{antes}fps={FPS},scale=1920:1080:force_original_aspect_ratio=decrease:flags={flags},"
              f"pad=1920:1080:(ow-iw)/2:(oh-ih)/2,setsar=1"
              + (f",crop=iw/1.1:ih/1.1,scale=1920:1080:flags={flags}" if z else "")
              + f"{depois},{cor},format=yuv420p")
        trab.append((k, s["t0"], n, vf))
        pos += s["t1"] - s["t0"]
    total = sum(t[2] for t in trab)
    feito, trava, erro = [0], threading.Lock(), []

    def um(t):
        k, t0, n, vf = t
        r = subprocess.run(["nice", "-n", "5", "ffmpeg", "-nostdin", "-y", "-v", "error", "-ss", f"{t0:.3f}", "-i", str(arq),
                            "-frames:v", str(n), "-vf", vf, "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                            "-g", "50", "-threads", "2", "-r", str(FPS), str(tmp / f"p{k:05d}.mp4")], capture_output=True, text=True)
        if r.returncode != 0:
            erro.append(r.stderr[-800:])
            return
        with trava:
            feito[0] += n
            if progresso:
                progresso(min(98, feito[0] / total * 98))

    def aud():
        r = subprocess.run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-i", str(arq), "-vn", "-filter_complex_script", str(tmp / "audio.txt"),
                            "-map", "[a]", "-c:a", "aac", "-b:a", "192k", "-ar", str(SR), str(audio)], capture_output=True, text=True)
        if r.returncode != 0:
            erro.append("áudio: " + r.stderr[-800:])

    w = max(1, (_nucleos() + 1) // 2)  # cada ffmpeg usa 2 threads
    with cf.ThreadPoolExecutor(w + 1) as ex:
        fa = ex.submit(aud)
        list(ex.map(um, trab))
        fa.result()
    if erro:
        raise RuntimeError("Render falhou: " + erro[0])
    lista = [f"p{k:05d}.mp4" for k, *_ in trab]
    if vinheta and (vin_inicio or vin_fim):  # 07/12: vinheta do canal no começo e/ou no fim
        vv, va, vd = _vinheta(Path(vinheta), tmp, lufs, vin_trecho)
        lista = ([vv.name] if vin_inicio else []) + lista + ([vv.name] if vin_fim else [])
        ent = ([va] if vin_inicio else []) + [audio] + ([va] if vin_fim else [])
        junto = tmp / "audio_vinheta.m4a"
        run(["ffmpeg", "-nostdin", "-y", "-v", "error", *[x for e in ent for x in ("-i", str(e))], "-filter_complex",
             "".join(f"[{i}:a]" for i in range(len(ent))) + f"concat=n={len(ent)}:v=0:a=1[a]", "-map", "[a]",
             "-c:a", "aac", "-b:a", "192k", "-ar", str(SR), str(junto)])
        audio = junto
        dur_final += vd * (int(vin_inicio) + int(vin_fim))
    (tmp / "lista.txt").write_text("".join(f"file '{n}'\n" for n in lista))
    saida = pasta / "rigel_final.mp4"
    run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(tmp / "lista.txt"), "-i", str(audio),
         "-map", "0:v", "-map", "1:a", "-c", "copy", "-movflags", "+faststart", str(saida)])
    shutil.rmtree(tmp, ignore_errors=True)
    if progresso:
        progresso(99)
    return saida, segs, dur_final


POSICOES = {"baixo": (2, 20), "cima": (6, 20), "meio": (10, 0)}  # alinhamento SSA (o filtro usa a numeração antiga: 6 = topo, 10 = meio) e margem


def queimar_legenda(video: Path, srt: Path, saida: Path, posicao="baixo"):
    """Legenda gravada na imagem (01/12): fonte clara com contorno, embaixo, tamanho para TV. Áudio sem mexer."""
    # estilo Netflix: sem serifa (Noto Sans: todas as escritas, com acentos), branco, contorno fino e sombra suave, centralizado embaixo
    est = ("FontName=Noto Sans,FontSize=17,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,BackColour=&H80000000,"
           "BorderStyle=1,Outline=1.1,Shadow=0.7,Alignment=%d,MarginV=%d,WrapStyle=2,Encoding=-1" % POSICOES.get(posicao, POSICOES["baixo"]))
    caminho = str(srt).replace("\\", "/").replace(":", "\\:").replace("'", "\\'")
    run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-i", str(video), "-vf", f"subtitles='{caminho}':force_style='{est}'",
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-threads", "0", "-c:a", "copy", "-movflags", "+faststart", str(saida)])
    return saida


def gerar_edl(segs, nome_fonte, fps_fonte, destino: Path):
    """EDL CMX3600: abre no DaVinci Resolve (File > Import > Timeline) apontando para o vídeo original."""
    fps = int(round(fps_fonte)) or 25
    linhas = ["TITLE: RIGEL EDIT PRO", "FCM: NON-DROP FRAME", ""]
    rec = 3600.0  # timeline começa em 01:00:00:00
    for i, s in enumerate(segs, 1):
        d = s["t1"] - s["t0"]
        linhas.append(f"{i:03d}  AX       AA/V  C        {tc(s['t0'], fps)} {tc(s['t1'], fps)} {tc(rec, fps)} {tc(rec + d, fps)}")
        linhas.append(f"* FROM CLIP NAME: {nome_fonte}")
        linhas.append("")
        rec += d
    destino.write_text("\n".join(linhas))
    return destino


# ---------------------------------------------------------------- exportar para outros editores
def gerar_xml_fcp7(segs, arq_original: Path, midia, destino: Path, titulo="Rigel Edit Pro"):
    """FCP7 XML (XMEML): abre no Filmora, DaVinci Resolve e Premiere. O editor pede para religar
    o vídeo original: aponte para o arquivo baixado junto."""
    from xml.sax.saxutils import escape
    fps_f = midia["fps"] or 25
    base = int(round(fps_f))
    ntsc = "TRUE" if abs(fps_f - base) > 0.01 else "FALSE"
    fr = lambda t: int(round(t * fps_f))
    total = fr(midia["duracao"])
    nome = escape(arq_original.name)
    rate = f"<rate><timebase>{base}</timebase><ntsc>{ntsc}</ntsc></rate>"
    arquivo_def = (f'<file id="f1"><name>{nome}</name><pathurl>file://localhost/{nome}</pathurl>{rate}'
                   f"<duration>{total}</duration><media><video><samplecharacteristics><width>{midia['largura']}</width>"
                   f"<height>{midia['altura']}</height></samplecharacteristics></video>"
                   f"<audio><channelcount>2</channelcount></audio></media></file>")
    v, a, pos = [], [], 0
    for i, s in enumerate(segs, 1):
        ini, fim = fr(s["t0"]), fr(s["t1"])
        d = fim - ini
        arq = arquivo_def if i == 1 else '<file id="f1"/>'
        comum = f"<name>{nome}</name><duration>{total}</duration>{rate}<start>{pos}</start><end>{pos + d}</end><in>{ini}</in><out>{fim}</out>{arq}"
        v.append(f'<clipitem id="v{i}">{comum}<link><linkclipref>v{i}</linkclipref></link><link><linkclipref>a{i}</linkclipref></link></clipitem>')
        a.append(f'<clipitem id="a{i}">{comum.replace(arquivo_def, chr(60) + "file id=" + chr(34) + "f1" + chr(34) + "/>")}'
                 f"<sourcetrack><mediatype>audio</mediatype><trackindex>1</trackindex></sourcetrack></clipitem>")
        pos += d
    xml = (f'<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE xmeml>\n<xmeml version="5"><sequence id="seq1">'
           f"<name>{escape(titulo)}</name><duration>{pos}</duration>{rate}<media>"
           f"<video><format><samplecharacteristics>{rate}<width>{midia['largura']}</width><height>{midia['altura']}</height>"
           f"</samplecharacteristics></format><track>{''.join(v)}</track></video>"
           f"<audio><track>{''.join(a)}</track></audio></media></sequence></xmeml>")
    destino.write_text(xml, encoding="utf-8")
    return destino


def srt_editado(palavras, segs, destino: Path, inicio=0.0):
    """Legenda já no tempo do vídeo editado (serve para qualquer editor e para o playout). inicio = vinheta antes."""
    mapa, pos = [], inicio
    for s in segs:
        mapa.append((s["t0"], s["t1"], pos))
        pos += s["t1"] - s["t0"]
    novas = []
    for p in palavras:
        for a, b, off in mapa:
            if a <= p["t0"] and p["t1"] <= b + 0.05:
                novas.append({**p, "t0": p["t0"] - a + off, "t1": min(p["t1"], b) - a + off})
                break
    return srt_de_palavras(novas, destino)


def pacote_clipes(arq, segs, pasta: Path, progresso=None):
    """Cada trecho mantido vira um MP4 numerado (01, 02…) num ZIP: arraste tudo, em ordem, para o CapCut."""
    import zipfile
    d = pasta / "clipes"
    d.mkdir(exist_ok=True)
    zipf = pasta / "rigel_clipes_capcut.zip"
    with zipfile.ZipFile(zipf, "w", zipfile.ZIP_STORED) as z:
        for i, s in enumerate(segs, 1):
            out = d / f"{i:03d}_{mmss(s['t0']).replace(':', 'm')}s.mp4"
            run(["ffmpeg", "-y", "-v", "error", "-ss", f"{s['t0']:.3f}", "-to", f"{s['t1']:.3f}", "-i", str(arq),
                 "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-c:a", "aac", "-b:a", "192k", str(out)])
            z.write(out, out.name)
            out.unlink()
            if progresso:
                progresso(i / len(segs) * 100)
    d.rmdir()
    return zipf
