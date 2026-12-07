"""Comandos rápidos do Rigel (grátis, sem IA): entende frases curtas em português."""
import copy, re, uuid

from pipeline import mmss, sem_acento
import resumo as R

AJUDA = (
    "Comandos que eu entendo:\n"
    "• corta de 02:10 a 02:30\n"
    "• corta os primeiros 15 segundos · corta os últimos 20 segundos\n"
    "• corta tudo depois de 18:40\n"
    "• mantém o corte 3 · corta o corte 3\n"
    "• mantém todas as chamadas · corta todas as chamadas\n"
    "• sem pausas · com pausas\n"
    "• cor docu · cor neutra · cor original\n"
    "• saída playout · saída youtube\n"
    "• melhora a imagem (SD com cara de HD) · sem realce\n"
    "• legenda em inglês · traduz para português (grátis, gravada no vídeo)\n"
    "• legenda em inglês em cima · no meio (posição)\n"
    "• dubla em espanhol (grátis) · dubla e legenda em espanhol\n"
    "• dubla em espanhol com a voz original (paga: pede confirmação)\n"
    "• corte de 1:30 com os pontos mais importantes (vira um projeto novo e já renderiza)\n"
    "• resumo de 1 minuto e fecha com a vinheta · abre com a vinheta · sem vinheta\n"
    "• mantém só 00:10-00:25, 01:02-01:30\n"
    "• lista · desfaz · renderiza"
)

T = r"(\d{1,2}:\d{2}(?::\d{2})?(?:[.,]\d+)?|\d+(?:[.,]\d+)?\s*(?:min(?:utos?)?|m)(?:\s*e?\s*\d+(?:[.,]\d+)?\s*(?:s|seg(?:undos?)?)?)?|\d+(?:[.,]\d+)?\s*(?:s|seg(?:undos?)?)?)"


def tempo(txt):
    txt = txt.strip().replace(",", ".")
    if ":" in txt:
        partes = [float(x) for x in txt.split(":")]
        s = 0.0
        for p in partes:
            s = s * 60 + p
        return s
    m = re.match(r"([\d.]+)\s*(?:min(?:utos?)?|m)\s*e?\s*([\d.]+)?", txt)
    if m:
        return float(m.group(1)) * 60 + float(m.group(2) or 0)
    return float(re.match(r"[\d.]+", txt).group(0))


def ordenar(job):
    job["cortes"].sort(key=lambda c: c["t0"])


def _guardar(job):
    h = job.setdefault("historico", [])
    h.append(copy.deepcopy({k: job.get(k) for k in ("cortes", "usar_silencios", "look", "destino", "vinheta")}))
    del h[:-20]


def _manual(job, a, b, txt):
    dur = job["midia"]["duracao"]
    a, b = max(0.0, a), min(dur, b)
    if b - a < 0.1:
        return f"Esse trecho não cabe no vídeo (duração {mmss(dur)})."
    _guardar(job)
    job["cortes"].append({"id": "m" + uuid.uuid4().hex[:5], "tipo": "manual", "t0": a, "t1": b,
                          "texto": txt, "ativo": True})
    ordenar(job)
    return f"Feito: corto de {mmss(a)} a {mmss(b)} ({b - a:.1f} s)."


def lista(job):
    if not job["cortes"]:
        return "Nenhum corte na lista."
    linhas = []
    for i, c in enumerate(job["cortes"], 1):
        marca = "✂" if c["ativo"] else "·"
        linhas.append(f"{marca} {i}. {mmss(c['t0'])}–{mmss(c['t1'])} {c.get('categoria') or c['tipo']}: {c.get('texto', '')[:60]}")
    return "\n".join(linhas)


def _abertura(job, f):
    """Vinheta = abertura do próprio vídeo, a não ser que peçam a do canal (arquivo em Configurações)."""
    if re.search(r"vinheta\s+do\s+canal", f):
        return None
    from pipeline import abertura
    t = abertura(job["arquivo"], job.get("palavras") or [], job["midia"]["duracao"])
    return list(t) if t else None


def executar(job, frase):
    """Retorna (resposta, acao). acao = 'renderizar' quando pedirem o render."""
    f = sem_acento(frase).strip().rstrip(".!")
    dur = job["midia"]["duracao"]
    ordenar(job)

    if re.fullmatch(r"(ajuda|help|\?|o que voce faz|comandos)", f):
        return AJUDA, None
    if re.fullmatch(r"(lista|mostra|ver)( os)? cortes?|lista", f):
        return lista(job), None
    if re.fullmatch(r"desfaz(er)?|volta( atras)?|undo", f):
        h = job.get("historico") or []
        if not h:
            return "Não tenho nada para desfazer.", None
        job.update(h.pop())
        return "Desfeito.", None
    if re.search(r"\b(renderiza|renderizar|manda ver|pode renderizar|exporta|exportar|finaliza)\b", f):
        return "Mandei para o render. Acompanhe a barra no topo.", "renderizar"

    # 07/12: corte/resumo com os pontos mais importantes (grátis, pela transcrição) → projeto novo, já renderiza
    faixa = re.search(rf"(?:corta|corte|tira|remove|apaga)\w*\s+(?:de|do|desde)?\s*{T}\s*(?:a|ate|-|ao)\s*{T}", f)
    vin = R.vinheta_pedida(f)
    if R.eh_pedido(f) and not faixa:
        alvo = R.duracao_pedida(f)
        if not alvo:
            return "De quanto tempo? Ex.: “corte de 1:30 com os pontos mais importantes”.", None
        if alvo >= dur * 0.9:
            return f"O vídeo tem {mmss(dur)}; peça um corte menor que isso.", None
        if not job.get("palavras"):
            return "Ainda estou transcrevendo o vídeo; preciso do texto para achar os pontos importantes. Peça de novo quando a análise terminar.", None
        evitar = [(c["t0"], c["t1"]) for c in job.get("cortes", []) if c.get("tipo") in ("chamada", "tela_final") and c.get("ativo")]
        vt = _abertura(job, f) if vin else None
        if vt:
            evitar.append(tuple(vt))  # a abertura vai inteira na vinheta: não repete no meio do corte
        trechos = R.escolher(job["palavras"], alvo, evitar, job.get("titulo") or "", dur)
        if not trechos:
            return "Não achei falas suficientes para montar o resumo.", None
        soma = sum(b - a for a, b in trechos)
        abre, fecha = vin or (False, False)
        qual = f" de abertura do vídeo ({mmss(vt[0])}–{mmss(vt[1])})" if vt else ""
        msg = (f"Montando o corte de {mmss(soma)} com {len(trechos)} trechos mais importantes"
               + (f", abrindo com a vinheta{qual}" if abre else "") + (f", fechando com a vinheta{qual}" if fecha else "")
               + ". Vira um projeto novo (este fica como está) e já vai para o render."
               + ("" if vt or not vin else " ⚠ Não achei a abertura do vídeo; diga “a vinheta é de 00:00 a 00:12”."))
        return msg, ("resumo", trechos, soma, abre, fecha, list(vt) if vt else None)
    mv = re.search(rf"vinheta\s+(?:e|fica|vai|esta)?\s*(?:de|do|da|entre)?\s*{T}\s*(?:a|ate|-|ao|e)\s*{T}", f)
    if mv and tempo(mv.group(2)) > tempo(mv.group(1)):  # "a vinheta é de 00:00 a 00:12"
        _guardar(job)
        v = job.get("vinheta") or {"inicio": False, "fim": True}
        if not (v.get("inicio") or v.get("fim")):
            v["fim"] = True
        v["trecho"] = [tempo(mv.group(1)), min(dur, tempo(mv.group(2)))]
        job["vinheta"] = v
        return f"Vinheta: {mmss(v['trecho'][0])}–{mmss(v['trecho'][1])} do vídeo, {'no começo' if v.get('inicio') else ''}{' e ' if v.get('inicio') and v.get('fim') else ''}{'no fim' if v.get('fim') else ''}. Toque em Renderizar.", None
    if vin:
        abre, fecha = vin
        if re.search(r"\b(sem|tira\w*|remove\w*)\s+(a\s+)?vinheta", f):
            abre = fecha = False
        _guardar(job)
        job["vinheta"] = {"inicio": abre, "fim": fecha, "trecho": _abertura(job, f) if (abre or fecha) else None}
        return ("Vinheta: " + (" e ".join(x for x in ["no começo" if abre else "", "no fim" if fecha else ""] if x) or "nenhuma")
                + ". Entra no próximo render."), None
    m = re.search(r"(?:mantem|mantenha|deixa|fica)\w*\s+(?:so|somente|apenas)\s+(.+)", f)
    if m:
        pares = re.findall(rf"{T}\s*(?:a|ate|-|ao)\s*{T}", m.group(1))
        trechos = sorted((tempo(a), tempo(b)) for a, b in pares if tempo(b) > tempo(a))
        if trechos:
            _guardar(job)
            job["cortes"] = [c for c in job["cortes"] if c.get("tipo") != "resumo"] + R.cortes_de([(max(0, a), min(dur, b)) for a, b in trechos], dur)
            ordenar(job)
            return f"Fica só: {', '.join(f'{mmss(a)}–{mmss(b)}' for a, b in trechos)} ({mmss(sum(b - a for a, b in trechos))}).", None
    m = faixa
    if m:
        a, b = tempo(m.group(1)), tempo(m.group(2))
        if b <= a:
            return "O fim precisa ser depois do início.", None
        return _manual(job, a, b, f"Corte pedido: {mmss(a)}–{mmss(b)}"), None
    m = re.search(rf"(?:corta|tira|remove)\w*\s+(?:os\s+)?primeiros?\s+{T}", f)
    if m:
        return _manual(job, 0, tempo(m.group(1)), "Começo cortado"), None
    m = re.search(rf"(?:comeca|inicia)\s+(?:em|no|a partir de)\s+{T}|(?:corta|tira)\w*\s+o\s+comeco\s+ate\s+{T}", f)
    if m:
        return _manual(job, 0, tempo(m.group(1) or m.group(2)), "Começo cortado"), None
    m = re.search(rf"(?:corta|tira|remove)\w*\s+(?:os\s+)?ultimos?\s+{T}", f)
    if m:
        return _manual(job, dur - tempo(m.group(1)), dur, "Final cortado"), None
    m = re.search(rf"(?:corta|tira|remove)\w*\s+(?:tudo|o final)\s+(?:depois de|a partir de|apos|desde)\s+{T}|termina\s+em\s+{T}", f)
    if m:
        return _manual(job, tempo(m.group(1) or m.group(2)), dur, "Final cortado"), None

    m = re.search(r"(mantem|mantenha|volta|restaura|desmarca|nao corta)\w*\s+(?:o\s+)?corte\s+(\d+)", f)
    if m or (m := re.search(r"(corta|marca|ativa)\w*\s+(?:o\s+)?corte\s+(\d+)", f)):
        i = int(m.group(2)) - 1
        if not 0 <= i < len(job["cortes"]):
            return f"Não existe o corte {i + 1}. Tenho {len(job['cortes'])}.", None
        _guardar(job)
        c = job["cortes"][i]
        c["ativo"] = m.group(1)[:3] in ("cor", "mar", "ati")
        return f"Corte {i + 1} ({mmss(c['t0'])}) {'vai sair' if c['ativo'] else 'fica no vídeo'}.", None
    m = re.search(r"(mantem|volta|corta|tira)\w*\s+(?:todas\s+)?(?:as\s+)?chamadas", f)
    if m:
        _guardar(job)
        ativo = m.group(1) in ("corta", "tira")
        n = 0
        for c in job["cortes"]:
            if c["tipo"] == "chamada":
                c["ativo"] = ativo
                n += 1
        return f"{n} chamadas {'vão sair' if ativo else 'ficam no vídeo'}.", None

    if re.search(r"\b(sem|tira|remove|corta)\w*\s+(as\s+|os\s+)?(pausas|silencios)", f):
        _guardar(job)
        job["usar_silencios"] = True
        return f"Pausas longas saem ({len(job.get('silencios', []))} trechos).", None
    if re.search(r"\b(com|mantem|deixa)\w*\s+(as\s+|os\s+)?(pausas|silencios)", f):
        _guardar(job)
        job["usar_silencios"] = False
        return "Pausas ficam no vídeo.", None
    m = re.search(r"\bcor\s+(docu|documentario|reality|neutr[ao]|broadcast|original)", f)
    if m:
        _guardar(job)
        job["look"] = {"neu": "neutro", "bro": "neutro", "ori": "original"}.get(m.group(1)[:3], "docu")
        return f"Cor: {job['look']}.", None
    m = re.search(r"\bsaida\s+(?:para\s+)?(o\s+)?(youtube|playout|canal)", f)
    if m:
        _guardar(job)
        job["destino"] = "youtube" if m.group(2) == "youtube" else "playout"
        return f"Saída: {job['destino']}.", None

    if re.search(r"\b(sem|tira\w*|desliga\w*)\s+(o\s+)?realce", f):
        _guardar(job)
        job["realce"] = False
        return "Realce desligado: imagem como veio.", None
    if re.search(r"(realce|melhor\w*\s+(a\s+)?(imagem|qualidade|resolucao)|cara de (hd|full ?hd)|\bfull ?hd\b|\bhd\b|\bsd\b|nitidez|upscale)", f):
        _guardar(job)
        job["realce"] = True
        return ("Realce ligado: no render a imagem é limpa de ruído, ampliada para Full HD com lanczos e ganha nitidez "
                "(melhora vídeo SD, mas não inventa detalhe que não existe). Diga “renderiza” para ver."), None
    # 01/12: tradução pelo chat — legenda gravada (grátis) ou dublagem IA (paga, pede confirmação)
    if re.search(r"\b(traduz\w*|traduc\w*|legend\w*|dubl\w*|versao em|em portugues|para (o )?portugues)", f):
        from idiomas import NOMES
        apelidos = {"pt": r"portugues|pt-?br|brasil|\bpt\b", "en": r"ingles|english|\ben\b", "es": r"espanhol|castelhano|\bes\b",
                    "zh": r"chines|mandarim", "ja": r"japones", "ko": r"coreano", "ar": r"arabe", "he": r"hebraico"}
        para = next((k for k, v in apelidos.items() if re.search(v, f)), None) or \
            next((k for k, v in NOMES.items() if sem_acento(v).lower() in f), None)
        if not para:
            return "Para qual idioma? Ex.: “legenda em inglês” ou “dubla em espanhol”.", None
        nome = NOMES.get(para, para)
        pos = "cima" if re.search(r"\b(em cima|no topo|acima|superior)\b", f) else "meio" if re.search(r"\b(no meio|centro|central)\b", f) else "baixo"
        onde = {"baixo": "embaixo", "cima": "em cima", "meio": "no meio"}[pos]
        ambos = bool(re.search(r"\bdubl", f) and re.search(r"legend", f))
        if re.search(r"\bdubl", f):
            paga = bool(re.search(r"\b(paga|pago|ia|elevenlabs|voz original|clonad\w*|profissional)\b", f))
            oque = "ambos" if ambos else "audio"
            extra = (" + legenda " + onde) if ambos else ""
            if not paga:
                return (f"Dublagem GRÁTIS em {nome}{extra} pedida: voz neural natural (masculina/feminina como no original), "
                        "música e efeitos preservados. Vídeo longo leva tempo; aviso aqui com o link quando ficar pronta. "
                        f"Para a voz original clonada (paga): “dubla em {nome.lower()} com a voz original”."), ("dublar", para, pos, oque, "gratis")
            if re.search(r"\bconfirm", f):
                return f"Dublagem PAGA (voz original) em {nome}{extra} pedida. Aviso aqui com o link quando ficar pronta.", ("dublar", para, pos, oque, "ia")
            m = max(1, round(job["midia"]["duracao"] / 60))
            return (f"Dublagem PAGA em {nome}{extra}: a voz ORIGINAL clonada (ElevenLabs), trilha preservada. Cobrada por minuto "
                    f"({m} min) na SUA conta ElevenLabs. Para seguir, escreva: “confirma dublagem paga em {nome.lower()}”. "
                    f"Grátis: “dubla em {nome.lower()}”."), None
        return (f"Legenda em {nome}, {onde}, pedida (grátis, padrão Netflix, gravada no vídeo + SRT). Sai do vídeo ORIGINAL; "
                f"aviso aqui com o link quando ficar pronta. Outras opções: “legenda em {nome.lower()} em cima”, "
                f"“dubla em {nome.lower()}”, “dubla e legenda em {nome.lower()}”."), ("legendar", para, pos)
    return ("Não entendi esse comando. Exemplos: “corte de 1:30 com os pontos mais importantes e fecha com a vinheta”, "
            "“corta de 02:10 a 02:30”, “sem pausas”, “legenda em inglês”. Escreva “ajuda” para a lista toda. "
            "Para pedidos 100% livres, cadastre uma chave de IA em Configurações: quando eu não entender, passo para a IA sozinho."), None
