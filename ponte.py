#!/usr/bin/env python3
"""Ponte ZapData -> Kie.ai -> prévia 30s (refrão) / completa após Pix.
Uso teste: python3 ponte.py simular  (gera com letra de exemplo)
Servidor:  python3 ponte.py servir [porta]  POST /pedido {telefone,titulo,estilo,letra,voz}
           GET /previa/<id>.mp3  GET /completa/<id>.mp3 (só após POST /pago/<id>)
"""
import json, os, subprocess, sys, threading, time, urllib.request, uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from kie_music import generate, status

ROOT = os.path.dirname(os.path.abspath(__file__))
PEDIDOS = os.path.join(ROOT, "pedidos")
os.makedirs(PEDIDOS, exist_ok=True)

def baixar(url, destino):
    with urllib.request.urlopen(url, timeout=120) as r, open(destino, "wb") as f:
        f.write(r.read())

def cortar_previa(completa, previa, inicio=30, duracao=30):
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", str(inicio), "-t", str(duracao),
                    "-i", completa, "-codec:a", "libmp3lame", "-q:a", "4", previa], check=True)

def processar(pedido, pid=None):
    pid = pid or uuid.uuid4().hex[:12]
    pasta = os.path.join(PEDIDOS, pid); os.makedirs(pasta)
    with open(os.path.join(pasta, "pedido.json"), "w") as f:
        json.dump({**pedido, "id": pid, "estado": "gerando"}, f, ensure_ascii=False)
    resp = generate(pedido.get("titulo", "Música Personalizada"), pedido["estilo"],
                    pedido["letra"], pedido.get("voz", "m"))
    task = resp["data"]["taskId"]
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
    completa = os.path.join(pasta, "completa.mp3")
    baixar(tracks[0]["audio_url"], completa)
    if len(tracks) > 1:
        baixar(tracks[1]["audio_url"], os.path.join(pasta, "completa2.mp3"))
    previa = os.path.join(pasta, "previa.mp3")
    cortar_previa(completa, previa)
    estado = {"id": pid, "estado": "previa_pronta", "task": task,
              "duracao": tracks[0].get("duration"), "previa": previa, "completa": completa}
    with open(os.path.join(pasta, "pedido.json"), "w") as f:
        json.dump({**pedido, **estado}, f, ensure_ascii=False)
    return estado

class Handler(BaseHTTPRequestHandler):
    def _json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(n) if n else b"{}"
        if self.path == "/pedido":
            try:
                pedido = json.loads(raw)
                # ZapData: variáveis podem vir em "variables"
                v = pedido.get("variables") or {}
                pedido = {**v, **{k: val for k, val in pedido.items() if k != "variables"}}
                pid = uuid.uuid4().hex[:12]
                def fundo():
                    try: processar(pedido, pid)
                    except Exception as e: print("erro pedido", pid, e, flush=True)
                threading.Thread(target=fundo, daemon=True).start()
                base = f"https://{self.headers.get('Host')}"
                self._json(200, {"id": pid, "estado": "gerando",
                                 "previa_url": f"{base}/previa/{pid}.mp3",
                                 "completa_url": f"{base}/completa/{pid}.mp3"})
            except Exception as e:
                self._json(500, {"erro": str(e)})
        elif self.path.startswith("/pago/"):
            pid = self.path.split("/")[2]
            arq = os.path.join(PEDIDOS, pid, "pedido.json")
            if not os.path.exists(arq): return self._json(404, {"erro": "pedido não encontrado"})
            d = json.load(open(arq)); d["estado"] = "pago"
            json.dump(d, open(arq, "w"), ensure_ascii=False)
            base = f"https://{self.headers.get('Host')}"
            self._json(200, {"id": pid, "estado": "pago", "completa_url": f"{base}/completa/{pid}.mp3"})
        else:
            self._json(404, {"erro": "rota desconhecida"})
    def do_GET(self):
        partes = self.path.strip("/").split("/")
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
        print(f"Ponte ouvindo na porta {porta}", flush=True)
        HTTPServer(("0.0.0.0", porta), Handler).serve_forever()
    else:
        print(json.dumps(processar({
            "telefone": "simulado", "titulo": "Teste Ponte",
            "estilo": "Arrocha, Brazilian romantic arrocha, male vocal", "voz": "m",
            "letra": "[Verso]\nHoje eu quero te dizer\nQue meu coração é seu\n[Refrão]\nFica comigo, meu amor\nFica comigo, por favor"}), ensure_ascii=False))
