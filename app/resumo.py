"""07/12 (Kennedy: "crie um corte de 1:30 com os pontos mais importantes e feche com a vinheta").
Resumo automático GRÁTIS (sem IA): escolhe as frases mais importantes da transcrição até a duração pedida,
em ordem cronológica, pulando chamadas de canal e tela final."""
import math, re
from collections import Counter

from pipeline import sem_acento

PARADAS = set("""
a o as os um uma uns umas de do da dos das em no na nos nas por pelo pela pelos pelas para pra pro com sem sob sobre entre ate
e ou mas que se como quando onde porque pois entao tambem ja nao sim mais menos muito muita muitos muitas pouco tudo todo toda
todos todas isso isto aquilo esse essa esses essas este esta estes estas aquele aquela ele ela eles elas eu tu voce voces nos
me te se lhe lhes meu minha seu sua nosso nossa dele dela ser sou e era foi sao estar estou esta estava ter tenho tem tinha
ha haver vai vou ir fazer faz fiz foi aqui ali la ai entao assim bem so mesmo ainda agora depois antes cada qual quais quem
tipo ne ta tá né ok entao gente coisa coisas vez vezes la cara
el la los las un una y o pero que en del al por para con sin es son fue era muy mas este esta eso yo tu usted ustedes
the a an and or but of to in on at by for with from is are was were be been it this that these those i you he she we they
not no yes so very just like what which who when where how there here have has had do does did will would can could
""".split())

PALAVRAS_NUM = {"um": 1, "uma": 1, "dois": 2, "duas": 2, "tres": 3, "quatro": 4, "cinco": 5, "seis": 6, "sete": 7, "oito": 8,
                "nove": 9, "dez": 10, "quinze": 15, "vinte": 20, "trinta": 30, "quarenta": 40, "cinquenta": 50, "sessenta": 60, "noventa": 90}

INTENCAO = re.compile(r"\b(resum\w*|melhores momentos|melhores partes|pontos? (mais )?importantes?|partes? (mais )?importantes?|"
                      r"principais (pontos|momentos|trechos)|highlights?|destaques?|teaser|trailer|compacto|versao (curta|reduzida|resumida))")
CORTE_DE = re.compile(r"\b(corte|clipe|video|versao|reels?|shorts?|chamada)\s+(curt[oa]\s+)?de\s+(\d|um|uma|dois|tres|meio|quinze|vinte|trinta|quarenta|noventa|sessenta)")


def duracao_pedida(f):
    """Segundos pedidos na frase (já sem acento, minúscula). Entende 1:30, 1 30, 1min30, 90 s, 1 minuto e meio, um minuto."""
    f = " " + f + " "
    for k, v in PALAVRAS_NUM.items():
        f = re.sub(rf"\b{k}\b", str(v), f)
    f = re.sub(r"\b(\d+)\s*min\w*\s+e\s+meio\b", lambda m: f"{m.group(1)}min30s", f)
    f = re.sub(r"\bmeio\s+minuto\b", "30s", f)
    m = re.search(r"\b(\d{1,2})\s*(?::|'|m\b|min(?:utos?)?\b|min(?=\d))\s*(?:e\s*)?(\d{1,2})\s*(?:s\b|seg\w*|\"|\b)", f)
    if m and int(m.group(2)) < 60:
        return int(m.group(1)) * 60 + int(m.group(2))
    m = re.search(r"\b(\d{1,2})\s+(\d{2})\s*(?:s\b|seg\w*)", f)  # "1 30 segundos" = 1:30
    if m and int(m.group(2)) < 60:
        return int(m.group(1)) * 60 + int(m.group(2))
    m = re.search(r"\b(\d+(?:[.,]\d+)?)\s*(?:min\w*|m\b)", f)
    if m:
        return float(m.group(1).replace(",", ".")) * 60
    m = re.search(r"\b(\d+)\s*(?:s\b|seg\w*)", f)
    if m:
        return float(m.group(1))
    m = re.search(r"\bde\s+(\d{1,3})\b", f)  # "corte de 90" sem unidade = segundos
    if m:
        return float(m.group(1))
    return None


def eh_pedido(f):
    return bool(INTENCAO.search(f) or CORTE_DE.search(f))


def frases(palavras):
    """Agrupa as palavras em frases: pontuação final, pausa maior que 0,8 s ou frase longa demais."""
    out, atual = [], []
    for i, p in enumerate(palavras):
        atual.append(p)
        prox = palavras[i + 1] if i + 1 < len(palavras) else None
        fim = re.search(r"[.!?…]$", p["w"]) or prox is None or prox["t0"] - p["t1"] > 0.8 or p["t1"] - atual[0]["t0"] > 22
        if fim:
            out.append({"t0": atual[0]["t0"], "t1": atual[-1]["t1"], "texto": " ".join(x["w"] for x in atual), "n": len(atual)})
            atual = []
    return out


def _termos(txt):
    return [w for w in re.findall(r"[a-z0-9]+", sem_acento(txt).lower()) if len(w) > 2 and w not in PARADAS]


def escolher(palavras, alvo, evitar=(), titulo="", duracao=0):
    """Devolve [(t0, t1)] mantidos, em ordem, somando perto de `alvo` segundos."""
    fs = [f for f in frases(palavras) if f["t1"] - f["t0"] >= 1.5 and f["n"] >= 4]
    fs = [f for f in fs if not any(a < f["t1"] and f["t0"] < b for a, b in evitar)]
    if not fs:
        return []
    tf = Counter(w for f in fs for w in _termos(f["texto"]))
    chave = set(_termos(titulo))
    total = len(fs)
    for i, f in enumerate(fs):
        ts = set(_termos(f["texto"]))
        s = sum(math.log1p(tf[w]) * (2 if w in chave else 1) for w in ts) / math.sqrt(max(4, f["n"]))
        if re.search(r"\d", f["texto"]):
            s *= 1.1  # números e datas costumam ser informação
        if i < max(2, total // 12):
            s *= 1.15  # a abertura apresenta o assunto
        f["s"] = s
    escolhidas, soma = [], 0.0
    for f in sorted(fs, key=lambda f: -f["s"]):
        d = f["t1"] - f["t0"] + 0.37
        if soma + d <= alvo * 1.06:
            escolhidas.append(f)
            soma += d
        if soma >= alvo * 0.94:
            break
    def montar(fs_):
        trechos = []
        for f in sorted(fs_, key=lambda f: f["t0"]):
            a, b = max(0.0, f["t0"] - 0.12), f["t1"] + 0.25
            if duracao:
                b = min(b, duracao)
            if trechos and a - trechos[-1][1] < 0.5:
                trechos[-1] = (trechos[-1][0], b)
            else:
                trechos.append((a, b))
        return trechos
    trechos = montar(escolhidas)
    # o que junta frases vizinhas soma as pausas entre elas: tira a menos importante até caber no pedido (+3%)
    while len(escolhidas) > 1 and sum(b - a for a, b in trechos) > alvo * 1.03:
        escolhidas.remove(min(escolhidas, key=lambda f: f["s"]))
        trechos = montar(escolhidas)
    return trechos


def cortes_de(trechos, duracao):
    """Tudo que não está nos trechos vira corte (tipo 'resumo'), para o render normal."""
    cortes, pos = [], 0.0
    for i, (a, b) in enumerate(trechos):
        if a - pos > 0.04:
            cortes.append({"id": f"r{i}", "tipo": "resumo", "t0": pos, "t1": a, "texto": "Fora do resumo", "ativo": True})
        pos = b
    if duracao - pos > 0.04:
        cortes.append({"id": "rfim", "tipo": "resumo", "t0": pos, "t1": duracao, "texto": "Fora do resumo", "ativo": True})
    return cortes


def vinheta_pedida(f):
    """(abre, fecha) ou None se a frase não fala de vinheta."""
    if "vinheta" not in f:
        return None
    fecha = bool(re.search(r"(fech\w*|termin\w*|encerr\w*|finaliz\w*|acab\w*)\s+(\w+\s+){0,3}vinheta|vinheta\s+(\w+\s+){0,3}(no|ao)\s+(fim|final)|(no|ao)\s+(fim|final)\s+(\w+\s+){0,3}vinheta", f))
    abre = bool(re.search(r"(abr[ae]\w*|comec\w*|inici\w*)\s+(\w+\s+){0,3}vinheta|vinheta\s+(\w+\s+){0,3}(no|ao)\s+(inicio|comeco)", f))
    if not fecha and not abre:
        fecha = True  # "com a vinheta" sem dizer onde: no fim
    return abre, fecha
