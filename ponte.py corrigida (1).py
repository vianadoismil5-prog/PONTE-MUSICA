#!/usr/bin/env python3
"""Ponte ZapData -> Kie.ai -> prévia 30s (refrão) / completa após Pix.
Versão 19/12: aceita o mini-fluxo "GERAR PREVIA" -> fluxo extrator -> Webhook.
Toda chamada que chega é registrada no log do Render ("WEBHOOK RECEBIDO"),
mesmo se vier incompleta, para separar problema da ZapData de problema da ponte.
Servidor: python3 ponte.py servir  -> POST /pedido {telefone, conexao, letra}
"""
import hashlib, json, os, re, subprocess, sys, threading, time, urllib.parse, urllib.request, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from kie_music import generate, status

ROOT = os.path.dirname(os.path.abspath(__file__))
PEDIDOS = os.path.join(ROOT, "pedidos")
os.makedirs(PEDIDOS, exist_ok=True)

ZAP_BASE = "https://webhook.zapdata.co/functions/v1/public-api"
_cache = {}
_recentes = {}
_lock = threading.Lock()

def zap(metodo, rota, corpo=None):
    chave = os.environ.get("ZAPDATA_API_KEY", "").strip()
    if not chave:
        raise RuntimeError("ZAPDATA_API_KEY não configurada no Render")
    req = urllib.request.Request(ZAP_BASE + rota, method=metodo,
        data=json.dumps(corpo).encode() if corpo is not None else None,
        headers={"Authorization": f"Bearer {chave}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read() or b"{}")

def _lista(resp):
    if isinstance(resp, list): return resp
    for k in ("data", "instances", "flows", "items", "results"):
        if isinstance(resp.get(k), list): return resp[k]
    return []

def descobrir_ids(numero_conexao="959275807", nome_fluxo="ENTREGAR PREVIA"):
    if "ids" in _cache: return _cache["ids"]
    inst = _lista(zap("GET", "/v1/instances"))
    fluxos = _lista(zap("GET", "/v1/flows"))
    print("instancias:", json.dumps(inst)[:800], flush=True)
    print("fluxos:", json.dumps(fluxos)[:800], flush=True)
    iid = next((str(i.get("id")) for i in inst
                if str(i.get("phone", "")).endswith(str(numero_conexao)[-4:])
                or str(i.get("name", "")).lower() == "music studio"), None)
    fluxo = next((f for f in fluxos
                  if nome_fluxo.lower() in str(f.get("name", "")).lower()), None)
    fid = str(fluxo.get("id")) if fluxo else None
    if not iid and fluxo and fluxo.get("instance_ids"):
        iid = str(fluxo["instance_ids"][0])
    if not iid:
        raise RuntimeError(f"instancia nao encontrada (fluxo={fid})")
    # O fid (fluxo "ENTREGAR PREVIA" da rota antiga) NAO e usado em nenhum
    # envio: a entrega vai por zapdata_send_message com o channel_id (iid).
    # Exigir o fid derrubava a entrega em 21/12 (a API devolve flows=[]).
    _cache["ids"] = (iid, fid)
    return iid, fid

MCP_URL = "https://webhook.zapdata.co/functions/v1/mcp"
_mcp_id = [0]
def mcp(metodo, params=None):
    token = os.environ.get("ZAPDATA_MCP_TOKEN", "").strip()
    if not token:
        raise RuntimeError("ZAPDATA_MCP_TOKEN não configurado no Render")
    _mcp_id[0] += 1
    corpo = {"jsonrpc": "2.0", "id": _mcp_id[0], "method": metodo, "params": params or {}}
    req = urllib.request.Request(MCP_URL, method="POST", data=json.dumps(corpo).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                 "Accept": "application/json, text/event-stream"})
    with urllib.request.urlopen(req, timeout=60) as r:
        texto = r.read().decode()
    for linha in texto.splitlines():
        if linha.startswith("data:"):
            return json.loads(linha[5:].strip())
    return json.loads(texto or "{}")

def entregar_previa(pedido, pid, previa_url):
    tel = "".join(c for c in str(pedido.get("telefone") or pedido.get("phone") or "") if c.isdigit())
    if not tel:
        print("sem telefone, prévia não disparada", pid, flush=True); return
    if len(tel) <= 11: tel = "55" + tel
    iid, fid = descobrir_ids(pedido.get("conexao", "959275807"))
    resp = mcp("tools/call", {"name": "zapdata_send_message", "arguments": {
        "phone": tel, "channel_id": iid, "type": "audio",
        "media_url": previa_url,
        "text": "Sua prévia chegou! 🎶 Ouça os 30 segundos da sua música:"}})
    print("entrega audio mcp", pid, tel, json.dumps(resp)[:500], flush=True)

TESTE_FONE = "5521991100497"

def _texto_mcp(resp):
    try:
        partes = resp["result"]["content"]
        return "\n".join(p.get("text", "") for p in partes if isinstance(p, dict))
    except Exception:
        return json.dumps(resp, ensure_ascii=False)

def teste_leitura():
    """Teste SOMENTE LEITURA (20/12): a ponte consegue achar o contato pelo
    telefone e ler a conversa dele via MCP? Fone fixo de teste, sem parametros."""
    saida = {"fone_teste": TESTE_FONE}
    r1 = mcp("tools/call", {"name": "zapdata_crm_contacts",
                            "arguments": {"search": TESTE_FONE, "limit": 5}})
    t1 = _texto_mcp(r1)
    saida["crm_resposta"] = t1[:1200]
    cid = None
    try:
        contatos = json.loads(t1).get("contatos", [])
        iguais = [c for c in contatos if str(c.get("telefone", "")) == TESTE_FONE]
        if iguais:
            esc = next((c for c in iguais if c.get("conexao") == "Music Studio"), iguais[0])
            cid = esc.get("contact_id")
    except Exception as e:
        saida["crm_parse_erro"] = str(e)
    if not cid:
        saida["veredito"] = "contato NAO encontrado pela busca"
        return saida
    saida["contact_id"] = cid
    r2 = mcp("tools/call", {"name": "zapdata_conversation_get",
                            "arguments": {"contact_id": cid, "limit": 50}})
    t2 = _texto_mcp(r2)
    up = t2.upper()
    saida["conversa_caracteres"] = len(t2)
    saida["conversa_resposta"] = t2[:2500]
    saida["tem_ficha"] = ("PACOTE" in up and "ESTILO" in up)
    saida["tem_letra"] = ("[INTRO]" in up or "[VERSO]" in up or "[REFR" in up)
    saida["veredito"] = "leu a conversa do contato"
    return saida

def _mcp_json(resp):
    try:
        return json.loads(_texto_mcp(resp))
    except Exception:
        return {}

def montar_da_conversa(pedido):
    """Rota nova (20/12): o webhook chega so com o telefone; a ponte le a
    conversa do cliente via MCP e monta a ficha (PACOTE/VALOR/ESTILO/VOZ/LETRA)
    sem o bloco de IA da ZapData. Retorna True se montou."""
    tel = "".join(c for c in str(pedido.get("telefone") or pedido.get("phone") or "") if c.isdigit())
    if not tel:
        return False
    if len(tel) <= 11:
        tel = "55" + tel
    pedido["telefone"] = tel
    r1 = mcp("tools/call", {"name": "zapdata_crm_contacts",
                            "arguments": {"search": tel, "limit": 10}})
    contatos = _mcp_json(r1).get("contatos", [])
    iguais = [c for c in contatos if str(c.get("telefone", "")) == tel]
    if not iguais:
        print("montar_da_conversa: contato nao achado", tel, flush=True)
        return False
    nome_conexao = str(pedido.get("conexao") or "")
    esc = next((c for c in iguais if nome_conexao and c.get("conexao") == nome_conexao),
               iguais[0])
    cid = esc.get("contact_id")
    if not cid:
        return False
    msgs = []
    offset = 0
    while True:
        r2 = mcp("tools/call", {"name": "zapdata_conversation_get",
                                "arguments": {"contact_id": cid, "limit": 100, "offset": offset}})
        lote = _mcp_json(r2).get("mensagens", [])
        if not lote:
            break
        msgs.extend(lote)
        if len(lote) < 100 or offset >= 600:
            break
        offset += len(lote)
    print("montar_da_conversa: mensagens lidas", len(msgs), tel, flush=True)
    textos = [str(m.get("texto") or "") for m in msgs
              if m.get("tipo") == "text" and m.get("de") in ("atendente", "automacao")]
    ficha = None
    ficha_i = -1
    for i, t in enumerate(textos):
        up = t.upper()
        if "PACOTE" in up and "ESTILO" in up:
            ficha = t  # fica a ultima: o pedido mais recente
            ficha_i = i
    if not ficha:
        print("montar_da_conversa: sem ficha na conversa", tel, flush=True)
        return False
    # Formato atual da ficha da atendente (21/12): "ESTILO MUSICAL: Sertanejo",
    # "VOZ: Masculina", "FICHA - Carol". A letra NAO vem dentro da ficha:
    # ela e uma mensagem separada da atendente, enviada antes da ficha.
    def _linha(padrao, texto):
        mm = re.search(padrao, texto, re.I | re.M)
        return mm.group(1).strip().strip("*").strip() if mm else ""
    estilo = (_linha(r"ESTILO\s+MUSICAL\s*:\s*(.+)", ficha)
              or _linha(r"ESTILO\s*:\s*(.+)", ficha))
    voz = _linha(r"VOZ\s*:\s*(.+)", ficha)
    nome = _linha(r"FICHA\s*[—\-–]\s*(.+)", ficha)
    if not estilo:
        print("montar_da_conversa: ficha sem estilo", tel, flush=True)
        return False
    letra = ""
    m = re.search(r"(?is)LETRA\s*:\s*(.+)$", ficha)
    if m and len(m.group(1).strip()) >= 80:
        letra = m.group(1).strip()
    else:
        melhor = None  # (tem_refrao, linhas, tamanho, texto)
        for t in textos[:ficha_i]:
            up = t.upper()
            if "PACOTE" in up or "PAGAMENTO" in up or "COMPROVANTE" in up or "R$" in t:
                continue
            linhas = t.count("\n") + 1
            if len(t) < 200 or linhas < 5:
                continue
            cand = (1 if "REFR" in up else 0, linhas, len(t), t)
            if melhor is None or cand[:3] > melhor[:3]:
                melhor = cand
        if melhor:
            letra = melhor[3].strip()
    if not letra:
        print("montar_da_conversa: sem letra na conversa", tel, flush=True)
        return False
    pedido["letra"] = letra
    pedido["estilo"] = estilo
    if voz:
        pedido["voz"] = voz
    if nome:
        pedido["titulo"] = "Para " + nome
    if not pedido.get("conexao"):
        pedido["conexao"] = esc.get("conexao") or "Music Studio"
    print("montar_da_conversa: ficha montada", tel,
          "| estilo", estilo, "| voz", voz or "?", "| letra chars", len(letra), flush=True)
    return True

def baixar(url, destino):
    with urllib.request.urlopen(url, timeout=120) as r, open(destino, "wb") as f:
        f.write(r.read())

def cortar_previa(completa, previa, duracao=30):
    try:
        total = float(subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", completa]).decode().strip())
    except Exception:
        total = 120
    inicio = max(0, min(total * 0.3, total - duracao))
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", str(inicio), "-t", str(duracao),
                    "-i", completa, "-codec:a", "libmp3lame", "-q:a", "4", previa], check=True)

# ---------- leitura flexível do que a ZapData manda ----------
def _textos(obj, out=None):
    out = [] if out is None else out
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, dict):
        for v in obj.values(): _textos(v, out)
    elif isinstance(obj, list):
        for v in obj: _textos(v, out)
    return out

def _achar_chave(obj, nomes):
    """Procura telefone/ficha em qualquer nível do JSON recebido."""
    achados = []
    def anda(o):
        if isinstance(o, dict):
            for k, v in o.items():
                if str(k).lower().replace("-", "_") in nomes and v not in (None, ""):
                    achados.append(v)
                anda(v)
        elif isinstance(o, list):
            for v in o: anda(v)
    anda(obj)
    return achados

def normalizar(dados, query=None):
    pedido = {}
    if query:
        pedido.update({k: v[0] if isinstance(v, list) and v else v for k, v in query.items()})
    if isinstance(dados, dict):
        pedido.update(dados)
        # recipientes comuns da ZapData: variables / flow_variables / data / payload
        for caixa in ("variables", "flow_variables", "data", "payload", "body"):
            inner = dados.get(caixa)
            if isinstance(inner, dict):
                for k, v in inner.items():
                    pedido.setdefault(k, v)
        for caixa in ("lead", "contact", "contato", "cliente"):
            inner = dados.get(caixa)
            if isinstance(inner, dict):
                for campo in ("telefone", "phone", "numero", "whatsapp", "telefone_br", "name", "nome"):
                    if inner.get(campo):
                        pedido.setdefault(campo, inner[campo])
        ai = dados.get("ai")
        if isinstance(ai, dict) and ai.get("response"):
            pedido.setdefault("letra", ai["response"])
        elif isinstance(ai, str):
            pedido.setdefault("letra", ai)
    # telefone pode estar aninhado em qualquer lugar
    if not any(pedido.get(c) for c in ("telefone", "phone", "numero", "whatsapp")):
        for cand in _achar_chave(dados, {"telefone", "phone", "numero", "whatsapp", "telefone_br", "phone_number"}):
            if str(cand).strip():
                pedido["telefone"] = cand; break
    # a ficha (PACOTE:/LETRA:) pode vir em qualquer campo de texto
    letra_atual = str(pedido.get("letra") or "")
    if "PACOTE" not in letra_atual.upper() or "LETRA" not in letra_atual.upper():
        for cand in _textos(dados):
            up = cand.upper()
            if "PACOTE" in up and "LETRA" in up and len(cand) > len(letra_atual):
                pedido["letra"] = cand; break
    if not pedido.get("letra"):
        for cand in _achar_chave(dados, {"ai_response", "response", "resposta", "ficha", "lyrics", "letra"}):
            if str(cand).strip():
                pedido["letra"] = cand; break
    return pedido

def _campo(texto, nome):
    m = re.search(r"(?i)(?:^|[\n\r|;•·>*-])\s*" + nome + r"\s*:\s*([^\n\r|;]+)", texto)
    return m.group(1).strip().strip("*").strip() if m else None

def _ficha(pedido):
    texto = str(pedido.get("letra") or "").replace("```", "").strip()
    print("pedido recebido chaves", list(pedido.keys()),
          "letra_inicio", texto[:300].replace("\n", " | "),
          "flow_variables", json.dumps(pedido.get("flow_variables"))[:800],
          "contact", json.dumps(pedido.get("contact"))[:400], flush=True)
    if not texto:
        raise RuntimeError("letra vazia: ai.response nao veio, geracao cancelada")
    m = re.search(r"(?is)LETRA\s*:\s*(.+)$", texto)
    if m:
        cabeca = texto[:m.start()]
        for chave in ("pacote", "valor", "estilo", "voz"):
            val = _campo(cabeca, chave)
            if val: pedido[chave] = val
        pedido["letra"] = m.group(1).strip().strip("*")
    if not pedido.get("estilo"):
        raise RuntimeError("ficha sem ESTILO, geracao cancelada: " + texto[:200])
    if not pedido.get("letra"):
        raise RuntimeError("ficha sem LETRA, geracao cancelada")
    voz = str(pedido.get("voz", "")).lower() or texto.lower()
    if "dueto" in voz:
        pedido["estilo"] = str(pedido.get("estilo", "pop")) + ", dueto masculino e feminino, male and female duet vocals"
        pedido["voz"] = "m"
    elif "femin" in voz:
        pedido["voz"] = "f"
    else:
        pedido["voz"] = "m"
    return pedido

def processar(pedido, pid=None):
    pedido = _ficha(pedido)
    pid = pid or uuid.uuid4().hex[:12]
    pasta = os.path.join(PEDIDOS, pid); os.makedirs(pasta, exist_ok=True)
    with open(os.path.join(pasta, "pedido.json"), "w") as f:
        json.dump({**pedido, "id": pid, "estado": "gerando"}, f, ensure_ascii=False)
    resp = generate(pedido.get("titulo", "Música Personalizada"), pedido["estilo"],
                    pedido["letra"], pedido.get("voz", "m"))
    print("kie generate", pid, json.dumps(resp)[:500], flush=True)
    task = (resp.get("data") or {}).get("taskId")
    if not task:
        raise RuntimeError(f"Kie recusou: {resp.get('msg') or resp}")
    tracks = []
    for _ in range(60):
        s = status(task); data = s.get("data") or {}
        if data.get("state") == "success":
            tracks = (data.get("response") or {}).get("data") or []
            break
        if data.get("state") in ("fail", "failed"):
            raise RuntimeError(f"Kie falhou: {data.get('failMsg')}")
        time.sleep(5)
    else:
        raise TimeoutError("Kie não concluiu em 5 min")
    if not tracks:
        raise RuntimeError("Kie concluiu sem faixas")
    completa = os.path.join(pasta, "completa.mp3")
    baixar(tracks[0].get("audio_url") or tracks[0].get("audioUrl"), completa)
    if len(tracks) > 1:
        baixar(tracks[1].get("audio_url") or tracks[1].get("audioUrl"),
               os.path.join(pasta, "completa2.mp3"))
    previa = os.path.join(pasta, "previa.mp3")
    cortar_previa(completa, previa)
    estado = {"id": pid, "estado": "previa_pronta", "task": task,
              "duracao": tracks[0].get("duration"), "previa": previa, "completa": completa}
    with open(os.path.join(pasta, "pedido.json"), "w") as f:
        json.dump({**pedido, **estado}, f, ensure_ascii=False)
    base = pedido.get("base_url") or "https://ponte-musica.onrender.com"
    try:
        entregar_previa(pedido, pid, f"{base}/previa/{pid}.mp3")
    except Exception as e:
        print("erro entrega", pid, e, flush=True)
    return estado

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def _json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
    def _ler_corpo(self):
        n = int(self.headers.get("Content-Length", 0) or 0)
        raw = self.rfile.read(n) if n else b""
        texto = raw.decode("utf-8", "replace")
        print("WEBHOOK RECEBIDO", self.command, self.path,
              "tipo", self.headers.get("Content-Type"), "corpo", texto[:2000].replace("\n", " | "), flush=True)
        if not texto.strip():
            return {}
        try:
            return json.loads(texto)
        except Exception:
            qs = urllib.parse.parse_qs(texto)
            return {k: v[0] if len(v) == 1 else v for k, v in qs.items()}
    def do_POST(self):
        rota = urllib.parse.urlparse(self.path).path.rstrip("/") or "/"
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        if rota in ("/pedido", "/webhook", "/gerar-previa", "/gerar_previa", "/previa"):
            try:
                dados = self._ler_corpo()
                pedido = normalizar(dados, query)
                letra_up = str(pedido.get("letra") or "").upper()
                if "PACOTE" not in letra_up or "LETRA" not in letra_up:
                    # rota nova: webhook so com telefone -> ponte le a conversa
                    try:
                        if not montar_da_conversa(pedido):
                            return self._json(200, {"estado": "sem_ficha_na_conversa"})
                    except Exception as e:
                        print("erro montar_da_conversa", e, flush=True)
                        return self._json(200, {"estado": "erro_leitura_conversa", "erro": str(e)})
                tel = "".join(c for c in str(pedido.get("telefone") or pedido.get("phone") or "") if c.isdigit())
                chave_dup = hashlib.sha256((tel + "|" + str(pedido.get("letra") or "")).encode()).hexdigest()
                agora = time.time()
                with _lock:
                    ant = _recentes.get(chave_dup)
                    if ant and agora - ant[0] < 600 and str(pedido.get("letra") or "").strip():
                        base = f"https://{self.headers.get('Host')}"
                        print("pedido duplicado ignorado", ant[1], flush=True)
                        return self._json(200, {"id": ant[1], "estado": "duplicado",
                            "previa_url": f"{base}/previa/{ant[1]}.mp3",
                            "completa_url": f"{base}/completa/{ant[1]}.mp3"})
                pedido["base_url"] = f"https://{self.headers.get('Host')}"
                pid = uuid.uuid4().hex[:12]
                with _lock:
                    _recentes[chave_dup] = (agora, pid)
                def fundo():
                    try: processar(pedido, pid)
                    except Exception as e: print("erro pedido", pid, e, flush=True)
                threading.Thread(target=fundo, daemon=True).start()
                base = pedido["base_url"]
                self._json(200, {"id": pid, "estado": "gerando",
                                 "previa_url": f"{base}/previa/{pid}.mp3",
                                 "completa_url": f"{base}/completa/{pid}.mp3"})
            except Exception as e:
                print("erro webhook", e, flush=True)
                self._json(200, {"estado": "erro_dados", "erro": str(e)})
        elif rota == "/teste-audio":
            try:
                d = self._ler_corpo()
                tel = "".join(c for c in str(d.get("telefone", "")) if c.isdigit())
                if len(tel) <= 11: tel = "55" + tel
                iid, _ = descobrir_ids(d.get("conexao", "959275807"))
                resp = mcp("tools/call", {"name": "zapdata_send_message", "arguments": {
                    "phone": tel, "channel_id": iid, "type": "audio",
                    "media_url": d["url"],
                    "text": "Sua prévia chegou! 🎶 Ouça os 30 segundos da sua música:"}})
                print("teste audio mcp", tel, json.dumps(resp)[:500], flush=True)
                self._json(200, resp)
            except Exception as e:
                self._json(500, {"erro": str(e)})
        elif rota.startswith("/pago/"):
            self._ler_corpo()
            pid = rota.split("/")[2]
            arq = os.path.join(PEDIDOS, pid, "pedido.json")
            if not os.path.exists(arq): return self._json(404, {"erro": "pedido não encontrado"})
            d = json.load(open(arq)); d["estado"] = "pago"
            json.dump(d, open(arq, "w"), ensure_ascii=False)
            base = f"https://{self.headers.get('Host')}"
            self._json(200, {"id": pid, "estado": "pago", "completa_url": f"{base}/completa/{pid}.mp3"})
        else:
            self._ler_corpo()
            print("rota desconhecida", rota, flush=True)
            self._json(404, {"erro": "rota desconhecida"})
    def do_GET(self):
        rota = urllib.parse.urlparse(self.path).path.rstrip("/") or "/"
        if rota == "/":
            return self._json(200, {"ponte": "no ar", "versao": "21-12-rota-nova-4"})
        if rota.startswith("/mcp-tools"):
            try:
                ini = mcp("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                         "clientInfo": {"name": "ponte-musica", "version": "1.0"}})
                tools = mcp("tools/list")
                return self._json(200, {"initialize": ini, "tools": tools})
            except Exception as e:
                return self._json(500, {"erro": str(e)})
        if rota.startswith("/teste-leitura"):
            try:
                return self._json(200, teste_leitura())
            except Exception as e:
                return self._json(500, {"erro": str(e)})
        if rota.startswith("/execucoes"):
            try:
                return self._json(200, zap("GET", "/v1/executions?limit=5"))
            except Exception as e:
                return self._json(500, {"erro": str(e)})
        partes = rota.strip("/").split("/")
        if len(partes) == 2 and partes[0] in ("previa", "completa"):
            pid = partes[1].replace(".mp3", "")
            if partes[0] == "completa":
                arq = os.path.join(PEDIDOS, pid, "pedido.json")
                if not os.path.exists(arq) or json.load(open(arq)).get("estado") != "pago":
                    return self._json(403, {"erro": "completa só após pagamento"})
            caminho = os.path.join(PEDIDOS, pid, partes[0] + ".mp3")
            if os.path.exists(caminho):
                dados = open(caminho, "rb").read()
                self.send_response(200); self.send_header("Content-Type", "audio/mpeg")
                self.send_header("Content-Length", str(len(dados))); self.end_headers()
                self.wfile.write(dados); return
        self._json(404, {"erro": "não encontrado"})
    def log_message(self, *a): pass

if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "servir":
        porta = int(os.environ.get("PORT", sys.argv[2] if len(sys.argv) > 2 else 8765))
        class Servidor(ThreadingHTTPServer):
            daemon_threads = True
            allow_reuse_address = True
        servidor = Servidor(("0.0.0.0", porta), Handler)
        print(f"Ponte ouvindo na porta {servidor.server_address[1]}", flush=True)
        servidor.serve_forever()
    else:
        print(json.dumps(processar({
            "telefone": "simulado", "titulo": "Teste Ponte",
            "estilo": "Arrocha, Brazilian romantic arrocha, male vocal", "voz": "m",
            "letra": "[Verso]\nHoje eu quero te dizer\nQue meu coração é seu\n[Refrão]\nFica comigo, meu amor\nFica comigo, por favor"}), ensure_ascii=False))
