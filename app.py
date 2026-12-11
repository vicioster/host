from flask import Flask, request, jsonify
import time, re, threading, json, os
from pathlib import Path
try:
    import requests as _req
except Exception:
    _req = None
app = Flask(__name__)
salas_activas = {}
# Archivo compartido: si Render corre con varios workers, el dict en memoria
# de cada worker es distinto y un worker borra pero otro sigue listando la sala.
# Con archivo, todos leen/escriben el mismo estado.
_SALAS_FILE = Path(os.environ.get("SALAS_FILE", "/tmp/salas_activas.json"))
# RLock: _load/_save tambien lo toman, y las requests lo toman entero
# (load -> modificar -> save). Sin esto, un keepalive del host y un
# /unirse del P2 que llegaban juntos se pisaban y el P2 desaparecia.
_SALAS_LOCK = threading.RLock()

# ================= 1.10.0 SAVESTATE / NETPLAY (nuevo frontend) =================
# El punto fijo NO va en salas_activas.json: un savestate KOF97 en b64 son
# 150-600KB. Si lo metemos ahi, cada /salas lista megabytes y Render se arrastra.
# Va en un archivo aparte por sala: /tmp/savestate_<CODIGO>.json
# En salas_activas.json solo queda metadata: hash, size, label, available.
# Asi /salas y /rooms siguen siendo livianos y el cliente viejo (o.py) no se rompe.
_SYNC_LOCK = threading.RLock()
def _savestate_path(codigo: str) -> Path:
    c = (codigo or "").strip().upper()
    safe = "".join(ch for ch in c if ch.isalnum() or ch in ("-", "_")) or "SALA"
    return Path(os.environ.get("SYNC_DIR", "/tmp")) / f"savestate_{safe}.json"
def _savestate_save(codigo, b64, h, size, label):
    try:
        with _SYNC_LOCK:
            p = _savestate_path(codigo)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps({"b64": b64, "hash": h or "", "size": int(size or 0), "label": label or "", "updated_at": time.time()}), encoding="utf-8")
            tmp.replace(p)
        return True
    except Exception as e:
        print(f"[SYNC] save error {codigo}: {e}")
        return False
def _savestate_load(codigo):
    try:
        p = _savestate_path(codigo)
        if not p.exists(): return None
        d = json.loads(p.read_text(encoding="utf-8") or "{}")
        if not isinstance(d, dict) or not d.get("b64"): return None
        return d
    except Exception as e:
        print(f"[SYNC] load error {codigo}: {e}")
        return None
def _savestate_delete(codigo):
    try:
        p = _savestate_path(codigo)
        if p.exists(): p.unlink()
    except Exception:
        pass
def _sync_meta_from_file(codigo):
    d = _savestate_load(codigo)
    if not d: return {"savestate_available": False, "savestate_hash": "", "savestate_size": 0, "sync_label": ""}
    return {"savestate_available": True, "savestate_hash": d.get("hash",""), "savestate_size": int(d.get("size") or 0), "sync_label": d.get("label","")}

def _load_salas():
    try:
        with _SALAS_LOCK:
            if _SALAS_FILE.exists():
                data = json.loads(_SALAS_FILE.read_text(encoding="utf-8") or "{}")
                if isinstance(data, dict):
                    salas_activas.clear()
                    salas_activas.update(data)
    except Exception as e:
        print(f"[SALAS] load error: {e}")

def _save_salas():
    try:
        with _SALAS_LOCK:
            tmp = _SALAS_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(salas_activas), encoding="utf-8")
            tmp.replace(_SALAS_FILE)
    except Exception as e:
        print(f"[SALAS] save error: {e}")
# ================= 1.9.0 CHAT =================
# Chat general del lobby (mockup): historial compartido por todos los que
# tienen la app abierta, no por sala. Mismo patron que las salas: lista en
# memoria + archivo en /tmp para que varios workers de Render vean lo mismo.
# Maximo 100 mensajes, los viejos se podan.
# 1.9.3 FIX DUPLICADOS (lado server, el que faltaba):
# El cliente 1.9.3 ya manda UN client_id unico por mensaje (lo genera en
# _chat_send) y el eco local usa esa misma clave. PERO el server lo ignoraba:
# guardaba id=str(time.time()) y no devolvia client_id, asi que el eco del
# server NUNCA coincidia con el eco local y _chat_seen no lo deduplicaba.
# El unico freno era "mismo nick+texto hace <10s", que falla si Render tarda
# >10s en despertar (cold start) -> el mensaje aparecia 2 veces, como en la
# captura. Ahora el server guarda y devuelve client_id, y el POST es
# idempotente: si llega 2 veces el mismo client_id (reintento / doble POST),
# no se agrega 2 veces.
# Tambien TTL 10 min por mensaje (rolling), igual que el cliente 1.9.1+.
_CHAT_TTL = 600  # segundos = 10 min
_mensajes_chat: list[dict] = []
_CHAT_FILE = Path(os.environ.get("CHAT_FILE", "/tmp/chat_mensajes.json"))
_CHAT_LOCK = threading.RLock()

def _load_chat():
    try:
        with _CHAT_LOCK:
            if _CHAT_FILE.exists():
                data = json.loads(_CHAT_FILE.read_text(encoding="utf-8") or "[]")
                if isinstance(data, list):
                    _mensajes_chat.clear()
                    _mensajes_chat.extend([m for m in data if isinstance(m, dict)])
                    # 1.9.3: podar por TTL 10 min (rolling por mensaje, igual
                    # que el cliente). Sin ts valido se conserva (seguro).
                    try:
                        _ahora = time.time()
                        _mensajes_chat[:] = [m for m in _mensajes_chat
                                             if not isinstance(m.get("ts"), (int, float))
                                             or (_ahora - m["ts"]) <= _CHAT_TTL]
                    except Exception:
                        pass
    except Exception as e:
        print(f"[CHAT] load error: {e}")

def _save_chat():
    try:
        with _CHAT_LOCK:
            tmp = _CHAT_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(_mensajes_chat[-100:]), encoding="utf-8")
            tmp.replace(_CHAT_FILE)
    except Exception as e:
        print(f"[CHAT] save error: {e}")

_country_cache = {}
_country_lock = threading.Lock()

def _flag_for_code(code: str) -> str:
    code = (code or "").strip().upper()
    if len(code) != 2 or not code.isalpha():
        return "🌐"
    return chr(127397 + ord(code[0])) + chr(127397 + ord(code[1]))

def _get_country(ip: str):
    """IP -> (codigo, nombre, bandera). Cache 24h. Solo pais."""
    ip = (ip or "").strip()
    if not ip or ip in ("127.0.0.1", "::1", ""):
        return ("", "", "🌐")
    with _country_lock:
        hit = _country_cache.get(ip)
        if hit and time.time() - hit[3] < 86400:
            return hit[:3]
    code, name, flag = ("", "", "🌐")
    try:
        if _req is not None:
            r = _req.get(f"http://ip-api.com/json/{ip}?fields=status,country,countryCode", timeout=2)
            if r.status_code == 200:
                d = r.json() or {}
                if d.get("status") == "success":
                    code = (d.get("countryCode") or "").upper()
                    name = d.get("country") or ""
                    flag = _flag_for_code(code)
    except Exception:
        pass
    with _country_lock:
        _country_cache[ip] = (code, name, flag, time.time())
    return (code, name, flag)

def _pais_desde_payload(data: dict, ip: str):
    code = (data.get("country_code") or data.get("host_country_code") or data.get("player2_country_code") or "").strip().upper()
    name = (data.get("pais") or data.get("host_pais") or data.get("player2_pais") or data.get("country") or "").strip()
    flag = (data.get("flag") or data.get("host_flag") or data.get("player2_flag") or "").strip()
    # Si flag llegó como código de 2 letras (ej. "AR"), convertirlo a emoji
    if flag and len(flag) == 2 and flag.isalpha():
        flag = _flag_for_code(flag.upper())
    if code and (not flag or flag == "🌐"):
        flag = _flag_for_code(code)
    if not code and ip:
        code, name, flag = _get_country(ip)
    if not flag or (len(flag) == 2 and flag.isalpha()):
        flag = _flag_for_code(code)
    return (code, name, flag)

def _display_game_name(raw, rom_fallback=""):
    """Nombre a mostrar en el lobby: NUNCA una ruta.
    Si raw es "C:\\roms\\kof97xt.zip" -> "kof97xt".
    Si raw es "KOF 97" (nombre custom de la gamelist) -> se deja tal cual.
    Si raw esta vacio, se deriva del rom."""
    s = (raw or "").strip() if isinstance(raw, str) else str(raw or "").strip()
    if not s:
        s = (rom_fallback or "").strip() if isinstance(rom_fallback, str) else str(rom_fallback or "").strip()
    if not s:
        return "Juego desconocido"
    # Ruta Windows o Unix -> quedarse con el archivo
    if "\\" in s or "/" in s:
        s = s.replace("\\", "/").rstrip("/").split("/")[-1]
    for _ext in (".zip", ".bin", ".iso", ".chd", ".7z", ".rar"):
        if s.lower().endswith(_ext):
            s = s[:-len(_ext)]
            break
    return s.strip() or "Juego desconocido"

def es_codigo_valido(codigo: str) -> bool:
    if not codigo: return False
    codigo = codigo.strip().upper()
    # Viejo (o.py / RetroBuda): U + 7 alfanum. Nuevo (frontend): ABC123 6 alfanum.
    # Si no aceptamos el nuevo, /crear del launcher da 400 y el test no arranca.
    return bool(re.fullmatch(r"U[A-Z0-9]{7}", codigo) or re.fullmatch(r"U[A-Z0-9]{6,10}", codigo) or re.fullmatch(r"[A-Z0-9]{6}", codigo))

def limpiar_expiradas(max_age=90):
    """Expira salas sin actividad reciente.
    El cliente host envía keepalive cada ~25s, así 90s sin update = sala muerta.
    Antes era 600s y las salas quedaban colgadas al cerrar el emulador.
    """
    _load_salas()
    ahora = time.time()
    _changed = False
    for k in list(salas_activas.keys()):
        v = salas_activas.get(k)
        if not v: continue
        if ahora - v.get("time", ahora) > max_age:
            del salas_activas[k]
            _savestate_delete(k)
            _changed = True
            print(f"[EXPIRA] {k} (sin keepalive > {max_age}s)")
        elif not es_codigo_valido(k):
            del salas_activas[k]
            _changed = True
        else:
            # NO borrar player2 por timeout aca. ESTE ERA EL BUG DEL ESPECTADOR:
            # el host hace keepalive cada 25s y el P2 cada 30s, pero si un
            # heartbeat se demoraba >90s (Render lento / red), esto borraba
            # al P2 en mitad de la partida y el lobby volvia a mostrar
            # "Esperando rival...". Entonces el 3ro hacia doble click,
            # el cliente veia player2 vacio y lo mandaba a JUGAR en vez
            # de preguntar por espectador (o chocaba con 409 sala llena).
            # Ahora el P2 solo se borra con /salir explicito, o cuando
            # expira TODA la sala (sin keepalive del host >90s, arriba).
            if "status" not in v:
                v["status"] = "en_curso" if v.get("player2") else "esperando"
                _changed = True
    if _changed:
        _save_salas()

def _extraer_codigo(codigo_url=None):
    if codigo_url: return codigo_url.strip().upper()
    q = (request.args.get("codigo") or request.args.get("code") or "").strip().upper()
    if q: return q
    data = request.get_json(silent=True) or {}
    if isinstance(data, dict):
        for k in ("codigo","code","host_code"):
            if data.get(k): return str(data[k]).strip().upper()
    if request.form:
        for k in ("codigo","code"):
            if request.form.get(k): return str(request.form.get(k)).strip().upper()
    return ""

def _extraer_jugador():
    data = request.get_json(silent=True) or {}
    if isinstance(data, dict):
        for k in ("jugador","player2","jugador2","p2","name","host"):
            if data.get(k): return str(data[k]).strip()
    if request.form:
        for k in ("jugador","player2","name"):
            if request.form.get(k): return str(request.form.get(k)).strip()
    return (request.args.get("jugador") or request.args.get("name") or "").strip()

def _sala_estado(codigo: str, sala: dict) -> dict:
    """Unica fuente de verdad para 'hay 2 jugadores?'."""
    p2 = (sala.get("player2") or "").strip()
    host = (sala.get("host") or "").strip()
    status = "en_curso" if p2 else "esperando"
    _out = {"codigo": (codigo or "").strip().upper(), "host": host, "player2": p2,
            "status": status, "llena": bool(p2), "jugadores": 2 if p2 else 1,
            "espectadores": sala.get("espectadores", 0),
            "juego": _display_game_name(sala.get("juego") or sala.get("game") or sala.get("title"), sala.get("rom") or ""),
            # 1.10.0 NETPLAY: sin esto el launcher nuevo no sabe si hay punto fijo ni con quien conectar
            "rom": sala.get("rom") or sala.get("juego",""),
            "core": sala.get("core","fbneo.dll"),
            "delay": sala.get("delay",2),
            "sync_label": sala.get("sync_label",""),
            "savestate_available": bool(sala.get("savestate_available") or _savestate_load(codigo) is not None),
            "savestate_hash": sala.get("savestate_hash",""),
            "savestate_size": sala.get("savestate_size",0),
            "host_ip": sala.get("ip",""), "host_port": sala.get("puerto",5000),
            "joiner_ip": sala.get("joiner_ip",""), "joiner_port": sala.get("joiner_port",5001),
            "joiner_name": sala.get("player2","")}
    # FIX SCORE: /estado tambien devuelve el marcador/modo, si no el P2 entra en [casual]
    for _k in ("score_p1", "score_p2", "score1", "score2", "marcador_p1", "marcador_p2",
               "score_mode", "modo", "mode", "ft", "formato", "score_format",
               "score_winner", "score_finished"):
        if _k in sala:
            _out[_k] = sala.get(_k)
    return _out

def _releer_p2_desde_archivo(codigo: str) -> dict:
    """Lee el archivo SIN tocar salas_activas. Sirve para fusionar un P2
    que entro JUSTO entre el load y el save del keepalive del host."""
    try:
        if _SALAS_FILE.exists():
            data = json.loads(_SALAS_FILE.read_text(encoding="utf-8") or "{}")
            if isinstance(data, dict):
                v = data.get((codigo or "").strip().upper()) or {}
                if isinstance(v, dict):
                    return v
    except Exception:
        pass
    return {}

def _borrar(codigo: str) -> bool:
    codigo = (codigo or "").strip().upper()
    if not codigo: return False
    _load_salas()
    if codigo in salas_activas:
        del salas_activas[codigo]
        _savestate_delete(codigo)
        _save_salas()
        print(f"[BORRAR] {codigo} borrado (persistido)")
        return True
    print(f"[BORRAR] {codigo} ya no estaba (idempotente 200)")
    return True

@app.route('/crear', methods=['POST'])
def crear_sala():
    data = request.get_json(silent=True) or {}
    codigo = (data.get("codigo") or data.get("code") or "").strip().upper()
    ip = data.get("ip"); puerto = data.get("puerto")
    juego = _display_game_name(data.get("juego") or data.get("game") or data.get("title") or data.get("game_name") or data.get("display_name"), data.get("rom") or "")
    host = data.get("host") or data.get("host_name") or data.get("nickname") or "Player"
    # FIX SCORE - BUG 1: _score_publish() manda solo codigo/game/host/score,
    # SIN ip/puerto. Antes esto daba 400 y el score NUNCA se guardaba.
    # Ahora: si es un update de score de una sala que ya existe, usar ip/puerto
    # guardados y NO dar 400. Solo dar 400 si ni hay ip/puerto ni sala previa.
    if not codigo or not es_codigo_valido(codigo):
        return jsonify({"error": "Código inválido o prohibido"}), 400
    if not ip or not puerto:
        _load_salas()
        _prev_room = salas_activas.get(codigo) or {}
        if _prev_room:
            ip = ip or _prev_room.get("ip")
            puerto = puerto or _prev_room.get("puerto")
            juego = _prev_room.get("juego") or juego
            host = _prev_room.get("host") or host
        if not ip or not puerto:
            return jsonify({"error": "Código inválido o prohibido"}), 400
    with _SALAS_LOCK:
        return _crear_sala_locked(codigo, ip, puerto, juego, host, data)

def _crear_sala_locked(codigo, ip, puerto, juego, host, data):
    limpiar_expiradas()
    # Borrar otras salas del mismo IP (excepto esta misma, para permitir keepalive)
    for k in list(salas_activas.keys()):
        if k != codigo and salas_activas[k].get("ip") == ip:
            del salas_activas[k]
    # Si la sala ya existe (keepalive), preservar player2 y espectadores
    # FIX 500: prev tiene que definirse ANTES de usarlo. Antes estaba 2 lineas abajo
    # y cada POST /crear y POST /rooms daba UnboundLocalError -> HTTP 500.
    prev = salas_activas.get(codigo) or {}
    # Nunca guardar una ruta como nombre del juego (bug lobby: mostraba C:\...\kof97xt.zip)
    juego = _display_game_name(juego, prev.get("rom") or data.get("rom") or "")
    code, name, flag = _pais_desde_payload(data, ip)
    _p2 = prev.get("player2", "")
    # FIX SCORE - BUG 2: preservar score de prev y pisar con lo que venga en data.
    # Antes el dict se reconstruia sin score_* y el P2 quedaba en [casual] 0-0.
    # 1.10.0 NETPLAY: preservar campos del frontend nuevo igual que el score.
    # Sin esto, el keepalive del host (/crear cada 25s) borraba rom/core/delay/
    # sync_label/savestate_available y el joiner veia la sala sin punto fijo.
    _net = {}
    for _nk in ("rom","core","delay","sync_label","savestate_available","savestate_hash","savestate_size","savestate_updated_at","joiner_ip","joiner_port","host_port"):
        if _nk in prev:
            _net[_nk] = prev[_nk]
    for _nk in ("rom","core","delay","sync_label","joiner_ip","joiner_port"):
        if _nk in data and data.get(_nk) is not None and str(data.get(_nk)).strip() != "":
            _net[_nk] = data.get(_nk)
    # savestate meta nunca se pisa con un keepalive vacio: solo con upload explicito o si ya habia archivo
    _sync_file = _savestate_load(codigo)
    if _sync_file:
        _net["savestate_available"] = True
        _net["savestate_hash"] = _sync_file.get("hash","")
        _net["savestate_size"] = int(_sync_file.get("size") or 0)
        _net["sync_label"] = _sync_file.get("label","") or _net.get("sync_label","")
    _score = {}
    for _k in ("score_p1", "score_p2", "score1", "score2",
               "marcador_p1", "marcador_p2",
               "score_mode", "modo", "mode", "ft", "formato", "score_format",
               "score_winner", "score_finished"):
        if _k in prev:
            _score[_k] = prev[_k]
    for _k in ("score_p1", "score_p2", "score1", "score2",
               "marcador_p1", "marcador_p2",
               "score_mode", "modo", "mode", "ft", "formato", "score_format",
               "score_winner", "score_finished"):
        if _k in data and data.get(_k) is not None and str(data.get(_k)).strip() != "":
            _score[_k] = data.get(_k)
    # Normalizar numeros y modo canonico
    try:
        for _nk in ("score_p1", "score_p2", "score1", "score2", "marcador_p1", "marcador_p2"):
            if _nk in _score:
                _score[_nk] = int(_score[_nk])
    except Exception:
        pass
    try:
        _m_raw = str(_score.get("score_mode") or _score.get("modo") or _score.get("mode") or _score.get("ft") or _score.get("formato") or _score.get("score_format") or "").strip().upper()
        _m_canon = ""
        if "FT3" in _m_raw:
            _m_canon = "FT3"
        elif "FT5" in _m_raw:
            _m_canon = "FT5"
        elif "FT10" in _m_raw:
            _m_canon = "FT10"
        elif "CASUAL" in _m_raw:
            _m_canon = "Casual"
        if _m_canon:
            _score["score_mode"] = _m_canon
            _score["modo"] = _m_canon
            _score["mode"] = _m_canon
            _score["ft"] = _m_canon
            _score["formato"] = _m_canon
            _score["score_format"] = _m_canon
        if "score_p1" in _score:
            _score["score1"] = _score["score_p1"]
            _score["marcador_p1"] = _score["score_p1"]
        if "score_p2" in _score:
            _score["score2"] = _score["score_p2"]
            _score["marcador_p2"] = _score["score_p2"]
    except Exception:
        pass
    salas_activas[codigo] = {
        "ip": ip, "puerto": puerto, "juego": juego,
        "host": host, "time": time.time(),
        **_score,
        **_net,
        "player2": _p2,
        # Host vivo = partida viva: el keepalive del host renueva tambien
        # al P2. Si el P2 salio, /salir ya lo borro y _p2 es "".
        "player2_time": time.time() if _p2 else prev.get("player2_time", 0),
        "status": "en_curso" if _p2 else "esperando",
        "player2_country_code": prev.get("player2_country_code", ""),
        "player2_pais": prev.get("player2_pais", ""),
        "player2_flag": prev.get("player2_flag", "🌐"),
        "espectadores": prev.get("espectadores", 0),
        "host_country_code": code, "host_pais": name, "host_flag": flag,
        "country_code": code, "pais": name, "flag": flag,
    }
    # Fusion: si el P2 entro justo entre el load y este save, el archivo
    # ya lo tiene y nuestro 'prev' no. Sin esto el keepalive lo borraba.
    _fresco = _releer_p2_desde_archivo(codigo)
    _p2_fresco = (_fresco.get("player2") or "").strip()
    if _p2_fresco and not salas_activas[codigo].get("player2"):
        salas_activas[codigo]["player2"] = _p2_fresco
        salas_activas[codigo]["player2_time"] = _fresco.get("player2_time", time.time())
        salas_activas[codigo]["player2_country_code"] = _fresco.get("player2_country_code", "")
        salas_activas[codigo]["player2_pais"] = _fresco.get("player2_pais", "")
        salas_activas[codigo]["player2_flag"] = _fresco.get("player2_flag", "🌐")
        salas_activas[codigo]["status"] = "en_curso"
        salas_activas[codigo]["espectadores"] = max(
            salas_activas[codigo].get("espectadores", 0), _fresco.get("espectadores", 0))
    _save_salas()
    print(f"[CREAR] {codigo} -> {ip}:{puerto} ({juego}) por {host} {flag} {code}")
    return jsonify({"status": "ok", "codigo": codigo})

@app.route('/salas', methods=['GET'])
def listar_salas():
    limpiar_expiradas(max_age=90)
    out = {}
    for k, v in salas_activas.items():
        if not es_codigo_valido(k):
            continue
        v = dict(v)
        # Salas viejas guardadas con ruta como juego -> mostrar solo el nombre
        try:
            v["juego"] = _display_game_name(v.get("juego") or v.get("game") or v.get("title"), v.get("rom") or "")
            v["game"] = v["juego"]; v["title"] = v["juego"]
        except Exception:
            pass
        # Status explicito para que el cliente no dependa solo del nombre del P2
        v["status"] = "en_curso" if v.get("player2") else "esperando"
        v["llena"] = bool(v.get("player2"))
        v["jugadores"] = 2 if v.get("player2") else 1
        out[k] = v
    return jsonify(out)

@app.route('/unirse/<codigo>', methods=['GET', 'POST'])
def unirse_sala(codigo):
    codigo = codigo.upper().strip()
    limpiar_expiradas()
    if codigo not in salas_activas:
        return jsonify({"error": "Sala no encontrada"}), 404
    sala = salas_activas[codigo]
    if request.method == 'GET':
        _s = dict(sala)
        _s["status"] = "en_curso" if _s.get("player2") else "esperando"
        _s["llena"] = bool(_s.get("player2"))
        _s["jugadores"] = 2 if _s.get("player2") else 1
        return jsonify(_s)
    data = request.get_json(silent=True) or {}
    rol = (data.get("rol") or "").strip().lower()
    jugador = _extraer_jugador()
    if rol in ("spectator", "espectador"):
        sala["espectadores"] = sala.get("espectadores", 0) + 1
        _save_salas()
        return jsonify({"status": "ok", "codigo": codigo, "rol": "spectator",
                        "player2": sala.get("player2", ""), "host": sala.get("host", ""),
                        "room_status": sala.get("status") or ("en_curso" if sala.get("player2") else "esperando")})
    if not jugador:
        return jsonify({"error": "falta jugador"}), 400
    actual = (sala.get("player2") or "").strip()
    if actual and actual.lower() != jugador.lower():
        return jsonify({"error": "sala llena", "player2": actual, "host": sala.get("host")}), 409
    ip_p2 = (data.get("ip") or data.get("joiner_ip") or "").strip()
    if not ip_p2:
        fwd = request.headers.get("X-Forwarded-For", "")
        ip_p2 = fwd.split(",")[0].strip() if fwd else ""
    code, name, flag = _pais_desde_payload(data, ip_p2)
    sala["player2"] = jugador
    sala["player2_time"] = time.time()
    sala["status"] = "en_curso"
    sala["player2_country_code"] = code
    sala["player2_pais"] = name
    sala["player2_flag"] = flag
    # 1.10.0 NETPLAY: el host necesita la IP/puerto del joiner para UDP directo.
    # Antes solo se guardaba el nombre, el launcher nuevo no sabia a donde mandar.
    sala["joiner_ip"] = ip_p2
    try: sala["joiner_port"] = int(data.get("joiner_port") or data.get("puerto") or 5001)
    except: sala["joiner_port"] = 5001
    if "delay" in data: sala["delay"] = data.get("delay")
    _save_salas()
    _sync = _sync_meta_from_file(codigo)
    print(f"[UNIRSE] {jugador} {flag} {code} -> {codigo} ({sala.get('host')} vs {jugador})")
    return jsonify({"status": "ok", "codigo": codigo, "host": sala.get("host"), "player2": jugador,
                    "host_ip": sala.get("ip",""), "host_port": sala.get("puerto",5000),
                    "joiner_ip": sala.get("joiner_ip",""), "joiner_port": sala.get("joiner_port",5001),
                    "juego": sala.get("juego",""), "rom": sala.get("rom") or sala.get("juego",""),
                    "core": sala.get("core","fbneo.dll"), "delay": sala.get("delay",2),
                    "score_p1": sala.get("score_p1",0), "score_p2": sala.get("score_p2",0),
                    **_sync})

@app.route('/salir/<codigo>', methods=['POST', 'DELETE', 'GET'])
@app.route('/salir', methods=['POST', 'DELETE', 'GET'])
def salir_sala(codigo=None):
    codigo = _extraer_codigo(codigo)
    jugador = _extraer_jugador()
    data = request.get_json(silent=True) or {}
    rol = (data.get("rol") or "").strip().lower() if isinstance(data, dict) else ""
    _load_salas()
    if not codigo:
        return jsonify({"error": "falta codigo"}), 400
    if codigo in salas_activas:
        sala = salas_activas[codigo]
        if rol in ("spectator", "espectador"):
            # El espectador solo baja el contador, NUNCA toca player2.
            # Antes el cliente ni siquiera avisaba que era espectador.
            sala["espectadores"] = max(0, sala.get("espectadores", 0) - 1)
            _save_salas()
            print(f"[SALIR] espectador {jugador} salio de {codigo}")
            return jsonify({"status": "ok", "codigo": codigo})
        actual = (sala.get("player2") or "").strip()
        if not jugador or not actual or actual.lower() == jugador.lower():
            sala["player2"] = ""; sala["player2_time"] = 0
            sala["player2_country_code"] = ""; sala["player2_pais"] = ""; sala["player2_flag"] = "🌐"
            sala["status"] = "esperando"
            _save_salas()
            print(f"[SALIR] {jugador} salio de {codigo}")
    return jsonify({"status": "ok", "codigo": codigo})

@app.route('/borrar/<codigo>', methods=['DELETE','GET','POST'])
def borrar_sala(codigo):
    codigo = _extraer_codigo(codigo); _borrar(codigo)
    return jsonify({"status": "borrado", "codigo": codigo})

@app.route('/borrar', methods=['POST','DELETE','GET'])
def borrar_sin():
    codigo = _extraer_codigo()
    if not codigo: return jsonify({"error": "falta codigo"}), 400
    _borrar(codigo); return jsonify({"status": "borrado", "codigo": codigo})

@app.route('/eliminar', methods=['POST','DELETE','GET'])
@app.route('/eliminar/<codigo>', methods=['POST','DELETE','GET'])
def eliminar_sala_post(codigo=None):
    codigo = _extraer_codigo(codigo)
    if not codigo: return jsonify({"error": "falta codigo"}), 400
    _borrar(codigo); return jsonify({"status": "borrado", "codigo": codigo})

@app.route('/cerrar', methods=['POST','DELETE','GET'])
@app.route('/cerrar/<codigo>', methods=['POST','DELETE','GET'])
@app.route('/terminar', methods=['POST','DELETE','GET'])
@app.route('/terminar/<codigo>', methods=['POST','DELETE','GET'])
def cerrar_sala(codigo=None):
    codigo = _extraer_codigo(codigo)
    if not codigo: return jsonify({"error": "falta codigo"}), 400
    _borrar(codigo); return jsonify({"status": "borrado", "codigo": codigo})

# ---- CHAT ----
@app.route('/chat', methods=['GET'])
@app.route('/mensajes', methods=['GET'])
def listar_chat():
    _load_chat()
    return jsonify(_mensajes_chat[-100:])

@app.route('/chat', methods=['POST'])
@app.route('/mensajes', methods=['POST'])
def enviar_chat():
    try:
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            data = {}
        nick = str(data.get("nick") or data.get("nickname") or data.get("nombre") or data.get("user") or "pc").strip() or "pc"
        texto = str(data.get("mensaje") or data.get("texto") or data.get("message") or data.get("text") or data.get("msg") or "").replace("\n", " ").replace("\r", " ").strip()[:300]
        if not texto:
            return jsonify({"ok": False, "error": "mensaje vacio"}), 400
        # 1.9.3: client_id del cliente (unico por mensaje). Sin el, el cliente
        # no puede deduplicar el eco del server y el mensaje sale 2 veces.
        _cid = str(data.get("client_id") or data.get("cid") or data.get("client_key") or "").strip()
        with _CHAT_LOCK:
            _load_chat()
            # 1.9.3 IDEMPOTENCIA: si ya existe un mensaje con este client_id
            # (reintento del cliente, doble POST, Render reintenta), NO
            # agregar otro. Devolver el historial tal cual.
            if _cid and any(str(m.get("client_id") or "") == _cid for m in _mensajes_chat):
                return jsonify({"ok": True, "duplicado": True, "mensajes": _mensajes_chat[-100:]})
            _msg = {"nick": nick[:30], "mensaje": texto, "texto": texto, "id": str(time.time()), "ts": time.time()}
            if _cid:
                _msg["client_id"] = _cid
            _mensajes_chat.append(_msg)
            del _mensajes_chat[:-100]
            _save_chat()
        return jsonify({"ok": True, "mensajes": _mensajes_chat[-100:]})
    except Exception as e:
        print(f"[CHAT] post error: {e}")
        return jsonify({"ok": False, "error": str(e)}), 500

# ================= 1.9.5 CONECTADOS =================
# Presencia en memoria: cada app abierta hace POST cada 10s con su nick.
# Sin heartbeat en 30s se considera desconectada y sale de la lista.
# Misma idea que el chat: si Render corre con varios workers, cada worker
# ve solo a los que le hicieron heartbeat a EL. Con 1 worker (plan actual)
# la lista es completa; si algun dia hay mas workers, habria que pasar
# esto a archivo como las salas. Por ahora, en memoria es suficiente.
_PRESENCE_TTL = 30  # segundos
_PRESENCE = {}  # nick -> last_seen (float)
_PRESENCE_LOCK = threading.Lock()

def _presence_online():
    _ahora = time.time()
    with _PRESENCE_LOCK:
        for _k in [k for k, v in _PRESENCE.items() if (_ahora - v) > _PRESENCE_TTL]:
            del _PRESENCE[_k]
        return sorted(_PRESENCE.keys())

@app.route('/presence', methods=['GET', 'POST'])
@app.route('/presencia', methods=['GET', 'POST'])
def presence():
    try:
        if request.method == 'POST':
            data = request.get_json(silent=True) or {}
            if not isinstance(data, dict):
                data = {}
            nick = str(data.get("nick") or data.get("nickname") or data.get("nombre") or data.get("user") or "pc").strip()[:30] or "pc"
            with _PRESENCE_LOCK:
                _PRESENCE[nick] = time.time()
        _online = _presence_online()
        return jsonify({"ok": True, "online": _online, "conectados": _online, "count": len(_online)})
    except Exception as e:
        print(f"[PRESENCE] error: {e}")
        return jsonify({"ok": False, "error": str(e)}), 500

@app.route('/ping', methods=['GET'])
def ping():
    return jsonify({"status": "ok"})

@app.route('/estado/<codigo>', methods=['GET'])
@app.route('/estado', methods=['GET', 'POST'])
def estado_sala(codigo=None):
    # Endpoint dedicado SOLO para preguntar "hay 2 jugadores?".
    # El cliente lo consulta en el doble click, sin depender de /salas.
    codigo = _extraer_codigo(codigo)
    with _SALAS_LOCK:
        _load_salas()
        if not codigo or codigo not in salas_activas:
            return jsonify({"error": "Sala no encontrada", "llena": False, "jugadores": 0}), 404
        return jsonify(_sala_estado(codigo, salas_activas[codigo]))

@app.route('/salas/<codigo>', methods=['DELETE','GET'])
def borrar_por_salas(codigo):
    codigo = _extraer_codigo(codigo)
    _load_salas()
    if request.method == 'GET':
        if codigo in salas_activas:
            _s = dict(salas_activas[codigo])
            _s["status"] = "en_curso" if _s.get("player2") else "esperando"
            _s["llena"] = bool(_s.get("player2"))
            _s["jugadores"] = 2 if _s.get("player2") else 1
            return jsonify(_s)
        return jsonify({"error": "Sala no encontrada"}), 404
    _borrar(codigo); return jsonify({"status": "borrado", "codigo": codigo})

SERVER_VERSION = "1.10.2"

@app.after_request
def _cors(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    resp.headers["Access-Control-Allow-Methods"] = "GET,POST,DELETE,OPTIONS"
    return resp

# ================= 1.10.0 ENDPOINTS /rooms (frontend nuevo) =================
# Son alias de /crear /salas /unirse /estado, pero con formato JSON nuevo
# {"ok":True,"room":{...}} que espera frontend_launcher_render.py.
# El cliente viejo (o.py) sigue usando /crear /salas /unirse y no se toca.
def _public_new(codigo, sala):
    s = _sala_estado(codigo, sala)
    return {
        "code": s["codigo"], "codigo": s["codigo"],
        "host_name": s.get("host",""), "joiner_name": s.get("player2",""),
        "juego": s.get("juego",""), "game": s.get("juego",""), "title": s.get("juego",""), "game_name": s.get("juego",""),
        "rom": s.get("rom") or s.get("juego",""), "core": s.get("core","fbneo.dll"),
        "ft": s.get("ft","FT3"), "mode": s.get("score_mode") or s.get("mode","FT3"),
        "delay": s.get("delay",2),
        "status": s.get("status","esperando"),
        "host_ip": s.get("host_ip",""), "host_port": s.get("host_port",5000),
        "joiner_ip": s.get("joiner_ip",""), "joiner_port": s.get("joiner_port",5001),
        "p1_score": s.get("score_p1",0), "p2_score": s.get("score_p2",0),
        "winner": s.get("score_winner",0),
        "savestate_available": s.get("savestate_available",False),
        "savestate_hash": s.get("savestate_hash",""), "savestate_size": s.get("savestate_size",0),
        "sync_label": s.get("sync_label",""),
        "espectadores": s.get("espectadores",0),
    }

def _gen_code():
    import random as _r, string as _s
    return "U" + "".join(_r.choices(_s.ascii_uppercase + _s.digits, k=7))

@app.route('/rooms', methods=['POST'])
def rooms_crear():
    data = request.get_json(silent=True) or {}
    # Aceptar formato nuevo y viejo
    codigo = (data.get("codigo") or data.get("code") or "").strip().upper()
    if not codigo: codigo = _gen_code()
    if not es_codigo_valido(codigo): return jsonify({"ok": False, "error": "codigo invalido"}), 400
    ip = data.get("host_ip") or data.get("ip") or ""
    puerto = data.get("host_port") or data.get("puerto") or 5000
    # Si no viene IP, usar la del request (Render pasa X-Forwarded-For)
    if not ip:
        fwd = request.headers.get("X-Forwarded-For","")
        ip = fwd.split(",")[0].strip() if fwd else (request.remote_addr or "")
    juego = _display_game_name(data.get("juego") or data.get("game") or data.get("title") or data.get("game_name") or data.get("display_name"), data.get("rom") or "")
    host = data.get("host_name") or data.get("host") or data.get("nickname") or "Player"
    # Rom aparte del nombre a mostrar: rom es para lanzar, juego es para el lobby.
    # Si no vino rom pero el juego crudo era un archivo .zip, usarlo como rom.
    _rom_raw = (data.get("rom") or "").strip() if isinstance(data.get("rom"), str) else ""
    if not _rom_raw:
        _jg_raw = str(data.get("juego") or data.get("game") or data.get("title") or "")
        if _jg_raw.lower().endswith((".zip", ".bin", ".iso", ".chd", ".7z", ".rar")):
            _rom_raw = _jg_raw
    data["rom"] = _rom_raw
    data["core"] = data.get("core") or "fbneo.dll"
    data["delay"] = data.get("delay", 2)
    data["sync_label"] = data.get("sync_label") or data.get("sync_point") or ""
    with _SALAS_LOCK:
        _crear_sala_locked(codigo, ip, puerto, juego, host, data)
    _load_salas()
    return jsonify({"ok": True, "code": codigo, "codigo": codigo, "room": _public_new(codigo, salas_activas.get(codigo, {}))}), 201

@app.route('/rooms', methods=['GET'])
def rooms_listar():
    limpiar_expiradas(max_age=90)
    with _SALAS_LOCK:
        _load_salas()
        out = [_public_new(k, v) for k, v in salas_activas.items() if es_codigo_valido(k)]
    return jsonify({"ok": True, "rooms": out})

@app.route('/rooms/<codigo>', methods=['GET'])
def rooms_get(codigo):
    codigo = (codigo or "").strip().upper()
    with _SALAS_LOCK:
        _load_salas()
        if codigo not in salas_activas: return jsonify({"ok": False, "error": "sala no existe"}), 404
        return jsonify({"ok": True, "room": _public_new(codigo, salas_activas[codigo])})

@app.route('/rooms/<codigo>/join', methods=['POST'])
def rooms_join(codigo):
    codigo = (codigo or "").strip().upper()
    data = request.get_json(silent=True) or {}
    jugador = (data.get("joiner_name") or data.get("jugador") or data.get("name") or data.get("player2") or "").strip()
    rol = (data.get("rol") or "").strip().lower()
    with _SALAS_LOCK:
        _load_salas()
        if codigo not in salas_activas: return jsonify({"ok": False, "error": "sala no existe"}), 404
        sala = salas_activas[codigo]
        if rol in ("spectator","espectador"):
            sala["espectadores"] = sala.get("espectadores",0)+1
            _save_salas()
            return jsonify({"ok": True, "room": _public_new(codigo, sala)})
        if not jugador: return jsonify({"ok": False, "error": "falta jugador"}), 400
        actual = (sala.get("player2") or "").strip()
        if actual and actual.lower() != jugador.lower():
            return jsonify({"ok": False, "error": "sala llena", "player2": actual}), 409
        ip_p2 = (data.get("joiner_ip") or data.get("ip") or "").strip()
        if not ip_p2:
            fwd = request.headers.get("X-Forwarded-For","")
            ip_p2 = fwd.split(",")[0].strip() if fwd else ""
        sala["player2"] = jugador
        sala["player2_time"] = time.time()
        sala["status"] = "en_curso"
        sala["joiner_ip"] = ip_p2
        try: sala["joiner_port"] = int(data.get("joiner_port") or 5001)
        except: sala["joiner_port"] = 5001
        _save_salas()
        return jsonify({"ok": True, "room": _public_new(codigo, sala)})

@app.route('/rooms/<codigo>/heartbeat', methods=['POST'])
def rooms_heartbeat(codigo):
    codigo = (codigo or "").strip().upper()
    data = request.get_json(silent=True) or {}
    with _SALAS_LOCK:
        _load_salas()
        if codigo not in salas_activas: return jsonify({"ok": False, "error": "sala no existe"}), 404
        sala = salas_activas[codigo]
        # Keepalive: solo pisa score si viene, nunca borra savestate ni joiner (bug viejo)
        for k in ("score_p1","score_p2","score1","score2","score_mode","modo","mode","ft"):
            if k in data: sala[k] = data[k]
        if "status" in data: sala["status"] = data["status"]
        sala["time"] = time.time()
        _save_salas()
        return jsonify({"ok": True, "room": _public_new(codigo, sala)})

@app.route('/rooms/<codigo>/score', methods=['POST'])
def rooms_score(codigo):
    codigo = (codigo or "").strip().upper()
    data = request.get_json(silent=True) or {}
    with _SALAS_LOCK:
        _load_salas()
        if codigo not in salas_activas: return jsonify({"ok": False, "error": "sala no existe"}), 404
        sala = salas_activas[codigo]
        for k in ("score_p1","score_p2","p1_score","p2_score"):
            if k in data:
                v = int(data[k])
                if "p1" in k: sala["score_p1"]=v; sala["score1"]=v; sala["marcador_p1"]=v
                else: sala["score_p2"]=v; sala["score2"]=v; sala["marcador_p2"]=v
        if "mode" in data: sala["score_mode"]=data["mode"]; sala["modo"]=data["mode"]; sala["mode"]=data["mode"]
        if "winner" in data: sala["score_winner"]=int(data["winner"])
        sala["time"] = time.time()
        _save_salas()
        return jsonify({"ok": True, "room": _public_new(codigo, sala)})

@app.route('/rooms/<codigo>/savestate', methods=['POST'])
def rooms_savestate_upload(codigo):
    codigo = (codigo or "").strip().upper()
    data = request.get_json(silent=True) or {}
    b64 = data.get("savestate_b64") or data.get("b64") or ""
    if not b64: return jsonify({"ok": False, "error": "falta savestate_b64"}), 400
    if len(b64) > 8*1024*1024: return jsonify({"ok": False, "error": "savestate muy grande (>8MB b64)"}), 413
    h = data.get("savestate_hash") or data.get("hash") or ""
    size = int(data.get("savestate_size") or 0)
    label = data.get("sync_label") or data.get("sync_point") or ""
    with _SALAS_LOCK:
        _load_salas()
        if codigo not in salas_activas: return jsonify({"ok": False, "error": "sala no existe"}), 404
        if not _savestate_save(codigo, b64, h, size, label):
            return jsonify({"ok": False, "error": "no se pudo guardar savestate"}), 500
        sala = salas_activas[codigo]
        sala["savestate_available"] = True
        sala["savestate_hash"] = h
        sala["savestate_size"] = size
        sala["sync_label"] = label or sala.get("sync_label","")
        sala["savestate_updated_at"] = time.time()
        sala["time"] = time.time()
        _save_salas()
        return jsonify({"ok": True, "savestate_hash": h, "savestate_size": size})

@app.route('/rooms/<codigo>/savestate', methods=['GET'])
def rooms_savestate_download(codigo):
    codigo = (codigo or "").strip().upper()
    with _SALAS_LOCK:
        _load_salas()
        if codigo not in salas_activas: return jsonify({"ok": False, "error": "sala no existe"}), 404
        d = _savestate_load(codigo)
        if not d: return jsonify({"ok": False, "error": "todavia no hay punto fijo"}), 404
        room = _public_new(codigo, salas_activas[codigo])
        room["savestate_b64"] = d.get("b64","")
        return jsonify({"ok": True, "room": room})

@app.route('/salas/<codigo>/savestate', methods=['GET','POST'])
def salas_savestate_alias(codigo):
    # Alias viejo para clientes que usan /salas/<codigo>/savestate
    if request.method == 'POST':
        return rooms_savestate_upload(codigo)
    return rooms_savestate_download(codigo)

@app.route('/rooms/<codigo>/start', methods=['POST'])
def rooms_start(codigo):
    codigo = (codigo or "").strip().upper()
    with _SALAS_LOCK:
        _load_salas()
        if codigo not in salas_activas: return jsonify({"ok": False, "error": "sala no existe"}), 404
        salas_activas[codigo]["status"] = "en_curso"
        salas_activas[codigo]["time"] = time.time()
        _save_salas()
        return jsonify({"ok": True, "room": _public_new(codigo, salas_activas[codigo])})

@app.route('/rooms/<codigo>/finish', methods=['POST'])
def rooms_finish(codigo):
    codigo = (codigo or "").strip().upper()
    data = request.get_json(silent=True) or {}
    with _SALAS_LOCK:
        _load_salas()
        if codigo not in salas_activas: return jsonify({"ok": False, "error": "sala no existe"}), 404
        sala = salas_activas[codigo]
        if "p1_score" in data: sala["score_p1"]=int(data["p1_score"]); sala["score1"]=int(data["p1_score"])
        if "p2_score" in data: sala["score_p2"]=int(data["p2_score"]); sala["score2"]=int(data["p2_score"])
        if "winner" in data: sala["score_winner"]=int(data["winner"])
        sala["status"] = "finished"
        sala["time"] = time.time()
        _save_salas()
        return jsonify({"ok": True, "room": _public_new(codigo, sala)})

@app.route('/rooms/<codigo>', methods=['DELETE'])
def rooms_delete(codigo):
    codigo = (codigo or "").strip().upper()
    _borrar(codigo)
    return jsonify({"ok": True})

@app.route('/', methods=['GET'])
def index():
    _load_salas()
    _load_chat()
    # 1.9.4: marcador para verificar en el navegador que version esta viva:
    # abrir https://host-1-uray.onrender.com/ debe decir server_version 1.9.4.
    # Si dice otra cosa o no dice nada, Render esta corriendo un app.py viejo.
    return jsonify({"status": "ok", "server_version": SERVER_VERSION, "salas_activas": len(salas_activas), "chat_mensajes": len(_mensajes_chat), "conectados": len(_presence_online()), "savestate_support": True, "netplay_support": True})

# ================= 1.10.1 REDIS TRAVERSAL (Host Code / UDP rendezvous) =================
# Redis almacena SOLO endpoints temporales. El trafico de juego sigue siendo UDP P2P.
import secrets
import redis
from flask import jsonify, request

_TRAV_HOST_TTL = 75       # el host renueva cada 20 s
_TRAV_CLIENT_TTL = 45     # el cliente reintenta la conexion tras registrarse
_TRAV_PREFIX = "arcade:trav:"

def _trav_redis():
    url = os.environ.get("REDIS_URL", "").strip()
    if not url:
        raise RuntimeError("REDIS_URL no esta configurada")
    return redis.from_url(url, decode_responses=True, socket_connect_timeout=5,
                          socket_timeout=5, health_check_interval=30)

def _trav_code(value):
    code = str(value or "").strip().upper()
    if not re.fullmatch(r"U[A-Z0-9]{6,10}", code) or not any(ch.isdigit() for ch in code):
        return None
    return code

def _trav_public_ipv4(value):
    """Devuelve la IPv4 publica normalizada o None. Rechaza privadas, loopback, link-local,
    multicast, CGNAT, reservadas e IPv6 (ENet del frontend solo usa IPv4).
    Para pruebas locales: TRAV_ALLOW_PRIVATE=1."""
    import ipaddress
    try:
        ip = ipaddress.ip_address(str(value or "").strip())
    except ValueError:
        return None
    if ip.version != 4:
        return None
    if os.environ.get("TRAV_ALLOW_PRIVATE") == "1":
        return str(ip)
    return str(ip) if ip.is_global else None

def _trav_endpoint(data):
    if not isinstance(data, dict):
        return None
    # 1) ip que descubrio el STUN (IPv4 del socket UDP). Se acepta SOLO si es IPv4 publica:
    #    evita que alguien registre direcciones de LAN o loopback para que el otro peer les escriba.
    # 2) si no vino o no es valida, la IP de origen del HTTP (X-Forwarded-For en Render) si es IPv4 publica.
    fwd = (request.headers.get("X-Forwarded-For", "").split(",")[0] or request.remote_addr or "").strip()
    ip = _trav_public_ipv4(data.get("ip")) or _trav_public_ipv4(fwd)
    try:
        port = int(data.get("port"))
    except (TypeError, ValueError):
        return None
    if not ip or port < 1 or port > 65535:
        return None
    name = str(data.get("name") or "")[:31]
    ep = {"ip": ip, "port": port, "name": name}
    # Endpoint LAN opcional (lip/lport): solo lo usa un peer con la MISMA IP publica (misma casa/red),
    # para no depender del hairpin NAT del router. Solo se aceptan IPv4 privadas.
    lan = _trav_lan_ipv4(data.get("lip"))
    try:
        lport = int(data.get("lport") or 0)
    except (TypeError, ValueError):
        lport = 0
    if lan and 1 <= lport <= 65535:
        ep["lip"] = lan
        ep["lport"] = lport
    return ep

def _trav_lan_ipv4(value):
    import ipaddress
    try:
        ip = ipaddress.ip_address(str(value or "").strip())
    except ValueError:
        return None
    if ip.version != 4 or ip.is_loopback or ip.is_unspecified or ip.is_multicast:
        return None
    return str(ip) if (ip.is_private or ip in ipaddress.ip_network("100.64.0.0/10")) else None

@app.route("/trav/host", methods=["POST"])
def trav_host_register():
    data = request.get_json(silent=True) or {}
    code = _trav_code(data.get("codigo"))
    endpoint = _trav_endpoint(data)
    if not code or not endpoint:
        return jsonify({"ok": False, "error": "codigo o endpoint invalido"}), 400
    # espectadores permitidos (frontend nuevo manda "spectators"; si falta, se asume que si)
    endpoint["spectators"] = data.get("spectators", True) is not False
    try:
        client = _trav_redis()
        client.setex(_TRAV_PREFIX + "host:" + code, _TRAV_HOST_TTL, json.dumps(endpoint, separators=(",", ":")))
        return jsonify({"ok": True, "codigo": code, "ttl": _TRAV_HOST_TTL})
    except Exception as error:
        app.logger.exception("Redis traversal host register failed")
        return jsonify({"ok": False, "error": "traversal storage unavailable"}), 503

@app.route("/trav/host/<codigo>", methods=["GET"])
def trav_host_lookup(codigo):
    code = _trav_code(codigo)
    if not code:
        return jsonify({"ok": False, "error": "codigo invalido"}), 400
    try:
        raw = _trav_redis().get(_TRAV_PREFIX + "host:" + code)
        if not raw:
            return jsonify({"ok": False, "error": "host code no encontrado"}), 404
        endpoint = json.loads(raw)
        return jsonify({"ok": True, **endpoint})
    except Exception:
        app.logger.exception("Redis traversal host lookup failed")
        return jsonify({"ok": False, "error": "traversal storage unavailable"}), 503

@app.route("/trav/client", methods=["POST"])
def trav_client_register():
    data = request.get_json(silent=True) or {}
    code = _trav_code(data.get("codigo"))
    endpoint = _trav_endpoint(data)
    if not code or not endpoint:
        return jsonify({"ok": False, "error": "codigo o endpoint invalido"}), 400
    try:
        client = _trav_redis()
        if not client.exists(_TRAV_PREFIX + "host:" + code):
            return jsonify({"ok": False, "error": "host code no encontrado"}), 404
        client.setex(_TRAV_PREFIX + "client:" + code, _TRAV_CLIENT_TTL,
                     json.dumps(endpoint, separators=(",", ":")))
        return jsonify({"ok": True, "codigo": code, "ttl": _TRAV_CLIENT_TTL})
    except Exception:
        app.logger.exception("Redis traversal client register failed")
        return jsonify({"ok": False, "error": "traversal storage unavailable"}), 503

@app.route("/trav/client/<codigo>", methods=["GET"])
def trav_client_lookup(codigo):
    code = _trav_code(codigo)
    if not code:
        return jsonify({"ok": False, "found": False, "error": "codigo invalido"}), 400
    try:
        raw = _trav_redis().get(_TRAV_PREFIX + "client:" + code)
        if not raw:
            return jsonify({"ok": True, "found": False})
        endpoint = json.loads(raw)
        return jsonify({"ok": True, "found": True, **endpoint})
    except Exception:
        app.logger.exception("Redis traversal client lookup failed")
        return jsonify({"ok": False, "found": False, "error": "traversal storage unavailable"}), 503

# ---- Espectadores (como Retrobuda --spectator --join CODE) ----
# Cada espectador registra su endpoint UDP publico; el host consulta la lista cada ~1 s, les abre el NAT
# (hole punch) y los acepta por ENet. Hash por sala: campo "ip:port" -> {"name","t"}. Los campos no
# expiran solos en Redis, por eso se filtran por "t" al leer.
_TRAV_SPEC_TTL = 45
_TRAV_SPEC_MAX = 32

@app.route("/trav/spectator", methods=["POST"])
def trav_spectator_register():
    data = request.get_json(silent=True) or {}
    code = _trav_code(data.get("codigo"))
    endpoint = _trav_endpoint(data)
    if not code or not endpoint:
        return jsonify({"ok": False, "error": "codigo o endpoint invalido"}), 400
    try:
        client = _trav_redis()
        raw_host = client.get(_TRAV_PREFIX + "host:" + code)
        if not raw_host:
            return jsonify({"ok": False, "error": "host code no encontrado"}), 404
        try:
            if json.loads(raw_host).get("spectators", True) is False:
                return jsonify({"ok": False, "error": "la sala no permite espectadores"}), 403
        except Exception:
            pass
        key = _TRAV_PREFIX + "spec:" + code
        if client.hlen(key) >= _TRAV_SPEC_MAX:
            _trav_spec_prune(client, key)
            if client.hlen(key) >= _TRAV_SPEC_MAX:
                return jsonify({"ok": False, "error": "demasiados espectadores"}), 429
        field = "%s:%d" % (endpoint["ip"], endpoint["port"])
        client.hset(key, field, json.dumps({"name": endpoint["name"], "t": int(time.time())}, separators=(",", ":")))
        client.expire(key, _TRAV_SPEC_TTL)
        return jsonify({"ok": True, "codigo": code, "ttl": _TRAV_SPEC_TTL})
    except Exception:
        app.logger.exception("Redis traversal spectator register failed")
        return jsonify({"ok": False, "error": "traversal storage unavailable"}), 503

def _trav_spec_prune(client, key):
    now = int(time.time())
    fresh = []
    for field, raw in (client.hgetall(key) or {}).items():
        try:
            t = int(json.loads(raw).get("t", 0))
        except Exception:
            t = 0
        if now - t > _TRAV_SPEC_TTL:
            client.hdel(key, field)
        else:
            fresh.append(field)
    return fresh

@app.route("/trav/spectators/<codigo>", methods=["GET"])
def trav_spectators_lookup(codigo):
    code = _trav_code(codigo)
    if not code:
        return jsonify({"ok": False, "error": "codigo invalido"}), 400
    try:
        fresh = _trav_spec_prune(_trav_redis(), _TRAV_PREFIX + "spec:" + code)
        # Lista plana "ip:port,ip:port": el parser JSON del frontend (rv::jsonGetString) solo lee valores simples.
        return jsonify({"ok": True, "count": len(fresh), "endpoints": ",".join(fresh)})
    except Exception:
        app.logger.exception("Redis traversal spectators lookup failed")
        return jsonify({"ok": False, "error": "traversal storage unavailable"}), 503

@app.route("/trav/close/<codigo>", methods=["POST"])
def trav_close(codigo):
    code = _trav_code(codigo)
    if not code:
        return jsonify({"ok": False, "error": "codigo invalido"}), 400
    try:
        client = _trav_redis()
        client.delete(_TRAV_PREFIX + "host:" + code, _TRAV_PREFIX + "client:" + code,
                      _TRAV_PREFIX + "spec:" + code)
        return jsonify({"ok": True, "closed": code})
    except Exception:
        app.logger.exception("Redis traversal close failed")
        return jsonify({"ok": False, "error": "traversal storage unavailable"}), 503

# Endpoint temporal de diagnostico Redis. Eliminar junto con REDIS_TEST_TOKEN
# una vez terminadas las pruebas de despliegue.
@app.route("/test-redis", methods=["GET"])
def test_redis():
    expected_token = os.environ.get("REDIS_TEST_TOKEN", "")
    provided_token = request.headers.get("X-Test-Token", "")
    if not expected_token or not secrets.compare_digest(expected_token, provided_token):
        return jsonify({"ok": False, "error": "Unauthorized"}), 401
    try:
        client = _trav_redis()
        client.ping()
        client.setex("arcade:redis:test", 60, "connection_ok")
        result = client.get("arcade:redis:test")
        client.delete("arcade:redis:test")
        return jsonify({"ok": result == "connection_ok", "connection": "connected",
                        "write": "ok", "read": "ok" if result == "connection_ok" else "failed",
                        "delete": "ok"})
    except Exception as error:
        app.logger.exception("Redis test failed")
        return jsonify({"ok": False, "error": str(error)}), 500

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=int(os.environ.get('PORT', '5000')))
