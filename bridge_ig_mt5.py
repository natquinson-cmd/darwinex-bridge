# -*- coding: utf-8 -*-
"""
═══════════════════════════════════════════════════════════════════════════
 PONT IG → MT5 (Darwinex Zero) — Réplication miroir des positions
═══════════════════════════════════════════════════════════════════════════
 Principe : "miroir d'événements". Le pont interroge l'API IG toutes les
 N secondes. Chaque position qui APPARAÎT chez IG est ouverte au marché
 sur MT5 ; chaque position qui DISPARAÎT chez IG est fermée sur MT5.
 Aucune décision de trading n'est prise ici — IG est la source de vérité.

 Sizing : réplication du risque relatif. IG donne la taille en CONTRATS,
 qu'on convertit en €/point via la valeur d'1 point d'1 contrat
 (« US Tech 100 (1€) » -> 1, « Allemagne 40 (5€) » -> 5). On applique
 ensuite le même €/point *proportionnellement à l'équité* du compte MT5
 (mode "réinvestissement" : les tailles suivent le capital).

 Garde-fous :
   1. Stop catastrophe posé sur chaque position MT5 dès l'ouverture
   2. Réconciliation au démarrage (état IG vs MT5 vs fichier d'état)
   3. Failsafe fin de journée : ferme tout MT5 orphelin (sans miroir IG)
   4. dry_run : simule sans envoyer d'ordre (pour valider sereinement)
   5. Alertes Telegram optionnelles sur chaque événement/erreur

 Usage :
   python bridge_ig_mt5.py            # boucle normale
   python bridge_ig_mt5.py --selftest # vérifie config + connexions, sans trader
   python bridge_ig_mt5.py --once     # un seul cycle de poll (debug)
   python bridge_ig_mt5.py --surveille # vérifie que le pont vit, le relance sinon (tâche PontDarwinexVeille)
═══════════════════════════════════════════════════════════════════════════
"""
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import struct
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import urllib.error
from datetime import datetime, time as dtime
from pathlib import Path

# Console Windows : forcer l'UTF-8 pour les emojis/symboles des logs
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

# ── Chemins ──────────────────────────────────────────────────────────────
HERE = Path(__file__).parent
CONFIG_FILE = HERE / "config.json"
STATE_FILE = HERE / "bridge_state.json"
LOG_FILE = HERE / "bridge.log"

# ── Surveillance (30/12/2026) ─────────────────────────────────────────────
# Le 30/12/2026, le VPS a redémarré sans réseau : le pont est mort au 1er échec de connexion
# IG, puis une fenêtre fermée l'a arrêté une 2e fois sans une ligne au journal. Le planificateur
# de tâches ne l'a pas relancé. D'où un signe de vie LOCAL (lisible même sans réseau) et une
# tâche séparée qui le lit toutes les 2 minutes.
ALIVE_FILE = HERE / "bridge_alive.txt"      # touché en continu par le pont ; contient son PID
WATCH_FILE = HERE / "surveillance.json"     # mémoire de la surveillance (relances, alerte en attente)
PAUSE_FILE = HERE / "PONT_EN_PAUSE"         # créé par stop_pont.bat : arrêt voulu, ne pas relancer
TASK_NAME = "PontDarwinex"
MUTEX_NAME = "PontIGDarwinexZero_4000093713"
FRESH_SECONDS = 90                          # signe de vie plus récent : le pont vit, ou vient de s'arrêter
FROZEN_SECONDS = 600                        # verrou tenu mais muet depuis 10 min : pont figé
_last_alive = 0.0

MAGIC = 20260611  # signature des ordres posés par le pont

# ── Battement de cœur (lu par le Trading Dashboard) ───────────────────────
# Sans lui, un pont MORT est indiscernable d'un pont qui n'a simplement rien à
# répliquer : le 09/09/2026, un redémarrage Windows l'a arrêté et deux trades DAX
# sont passés à la trappe sans la moindre alerte (un processus mort n'alerte pas).
DEFAULT_FB_URL = "https://portfolio-dashboard-f0c69-default-rtdb.firebaseio.com"
FB_HEARTBEAT_PATH = "dashboard/pontIG"
HEARTBEAT_SECONDS = 60          # 1 écriture/minute au plus (la boucle tourne toutes les 5 s)
_last_hb = 0.0                  # horodatage du dernier envoi
_last_event = None              # dernier événement notable, joint au prochain battement

# ── P&L latent en direct (lu par le Trading Dashboard) ──────────────────────
# Calculé depuis la réponse /positions que le cycle reçoit DÉJÀ : aucune requête IG en plus.
# Nœud SÉPARÉ de FB_HEARTBEAT_PATH : le battement y fait un PUT qui effacerait un sous-nœud.
FB_LIVE_PATH = "dashboard/pontLive"
LIVE_SECONDS = 5                # 1 écriture / 5 s au plus tant qu'une position est ouverte
_last_live = 0.0                # horodatage du dernier envoi
_live_open = False              # dernier envoi : au moins une position ouverte ?
_live_retry = 0.0               # Firebase injoignable : pas de nouvel essai avant cet instant

# ── Verrou anti-doublon ────────────────────────────────────────────────────
# Garantit qu'UN SEUL pont peut tourner. Si un second démarre, il ne peut pas
# acquérir le verrou et s'arrête immédiatement → JAMAIS de positions en double.
_instance_lock = None  # référence globale : tant qu'elle vit, le verrou tient


def acquire_single_instance():
    """True si ce process obtient le verrou exclusif ; False si un pont tourne déjà.
    Windows : mutex nommé du noyau. Linux/Mac : verrou fcntl sur un fichier."""
    global _instance_lock
    name = MUTEX_NAME
    if sys.platform == "win32":
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateMutexW(None, False, name)
        ERROR_ALREADY_EXISTS = 183
        if not handle or kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
            return False
        _instance_lock = handle  # garder le handle ouvert = garder le verrou
        return True
    else:
        import fcntl
        f = open(HERE / "bridge.lock", "w")
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        f.write(str(os.getpid()))
        f.flush()
        _instance_lock = f
        return True


def signe_de_vie():
    """Horodate ALIVE_FILE (au plus toutes les 10 s). Seul le pont qui tient le verrou l'écrit."""
    global _last_alive
    if _instance_lock is None or time.time() - _last_alive < 10:
        return
    _last_alive = time.time()
    try:
        ALIVE_FILE.write_text(str(os.getpid()), encoding="ascii")
    except Exception:
        pass   # ne doit jamais gêner le pont

# ── Logging ──────────────────────────────────────────────────────────────
# Handlers : fichier toujours ; console seulement si elle existe (pythonw/VPS = pas de console)
_handlers = [logging.FileHandler(LOG_FILE, encoding="utf-8")]
if sys.stdout is not None:
    _handlers.append(logging.StreamHandler(sys.stdout))
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=_handlers,
)
log = logging.getLogger("bridge")


# ══════════════════════════════════════════════════════════════════════════
# CONFIG & ÉTAT
# ══════════════════════════════════════════════════════════════════════════
def load_config():
    if not CONFIG_FILE.exists():
        log.error("config.json introuvable. Copiez config.example.json -> config.json et remplissez-le.")
        sys.exit(1)
    cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    for k in ("api_key", "username", "password"):
        if not cfg["ig"].get(k):
            log.error(f"config.json : champ ig.{k} manquant (mêmes identifiants que le bouton 'Synchroniser IG' du dashboard).")
            sys.exit(1)
    return cfg


def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {"map": {}}  # dealId IG -> {ticket, symbol, volume, ig_size}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=1), encoding="utf-8")


# ══════════════════════════════════════════════════════════════════════════
# TELEGRAM (optionnel)
# ══════════════════════════════════════════════════════════════════════════
def tg_alert(cfg, msg, parse_mode=None):
    """Envoie l'alerte. Retourne True seulement si Telegram l'a acceptée."""
    tok = cfg.get("telegram", {}).get("bot_token", "")
    chat = cfg.get("telegram", {}).get("chat_id", "")
    if not tok or not chat:
        return False
    import ssl
    payload = {"chat_id": chat, "text": f"Pont IG → MT5\n{msg}"}
    if parse_mode:
        payload["parse_mode"] = parse_mode
    data = json.dumps(payload).encode()
    url = f"https://api.telegram.org/bot{tok}/sendMessage"
    # Voie sûre (certifi si dispo, sinon magasin système) ; repli sans vérif si le
    # magasin de CA racine du VPS n'est pas à jour (notification non critique).
    try:
        import certifi
        safe = ssl.create_default_context(cafile=certifi.where())
    except Exception:
        safe = ssl.create_default_context()
    unverified = ssl.create_default_context()
    unverified.check_hostname = False
    unverified.verify_mode = ssl.CERT_NONE
    last = None
    for ctx in (safe, unverified):
        try:
            req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=10, context=ctx)
            return True
        except Exception as e:  # l'alerte ne doit jamais faire tomber le pont
            last = e
    log.warning(f"Alerte Telegram impossible : {last}")
    return False


# ══════════════════════════════════════════════════════════════════════════
# BATTEMENT DE CŒUR FIREBASE (jamais bloquant)
# ══════════════════════════════════════════════════════════════════════════
def fb_write(cfg, path, payload, timeout=8):
    """Écrit dans Firebase. NE DOIT JAMAIS faire tomber le pont : on avale tout.
    Désactivable par config : {"firebase": {"disabled": true}}.
    Clé secrète de la base (règles verrouillées, 05/10/2026) : variable d'environnement FIREBASE_DB_SECRET,
    sinon config.json {"firebase": {"secret": "..."}} (fichier local, jamais versionné). Sans clé : comme avant."""
    fb = cfg.get("firebase", {}) or {}
    if fb.get("disabled"):
        return False
    url = fb.get("db_url") or DEFAULT_FB_URL
    secret = os.environ.get("FIREBASE_DB_SECRET") or fb.get("secret")
    try:
        full = url.rstrip("/") + "/" + path.strip("/") + ".json"
        if secret:
            full += "?auth=" + urllib.parse.quote(secret, safe="")
        data = json.dumps(payload).encode()
        req = urllib.request.Request(full, data=data,
                                     headers={"Content-Type": "application/json"}, method="PUT")
        urllib.request.urlopen(req, timeout=timeout).read()
        return True
    except Exception as e:
        log.debug(f"Firebase indisponible ({e})")   # volontairement silencieux
        return False


def note_event(txt):
    """Mémorise le dernier événement notable, joint au prochain battement."""
    global _last_event
    _last_event = str(txt)[:200]


def heartbeat(cfg, state, event=None, ok=True, force=False):
    """Publie l'état vivant du pont. Limité à 1 écriture par minute sauf force=True.
    Ne fait AUCUN appel réseau vers IG : uniquement des données déjà en mémoire."""
    global _last_hb
    now = time.time()
    if not force and (now - _last_hb) < HEARTBEAT_SECONDS:
        return
    _last_hb = now
    if event:
        note_event(event)
    acc = None
    try:
        acc = mt5.account_info() if mt5 is not None else None
    except Exception:
        pass
    mirrors = sum(1 for e in (state.get("map") or {}).values()
                  if isinstance(e, dict) and not e.get("ignored") and e.get("ticket") not in (None, -1))
    payload = {
        "at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "ok": bool(ok),
        "dryRun": bool(cfg.get("dry_run")),
        "mirrors": mirrors,
        "mt5Connected": acc is not None,
        "mt5Equity": round(float(acc.equity), 2) if acc else None,
        "mt5Currency": (acc.currency if acc else None),
        "lastEvent": _last_event,
    }
    fb_write(cfg, FB_HEARTBEAT_PATH, payload)


# ══════════════════════════════════════════════════════════════════════════
# CLIENT IG (REST v2 — même API que le dashboard)
# ══════════════════════════════════════════════════════════════════════════
IG_BASE = "https://api.ig.com/gateway/deal"


# ══════════════════════════════════════════════════════════════════════════
# DOUBLE AUTHENTIFICATION IG (optionnelle, 19/10/2026)
# ══════════════════════════════════════════════════════════════════════════
# Avec la double authentification activée, l'API IG du compte réel exige le code à 6 chiffres
# de l'appli d'authentification COLLÉ au mot de passe (FAQ IG). Le pont calcule lui-même ce code
# (TOTP RFC 6238, comme Google Authenticator) à partir de la clé secrète affichée par IG à l'activation :
# variable d'environnement IG_TOTP_SECRET, sinon config.json {"ig": {"totp_secret": "..."}}.
# Sans clé : mot de passe seul, comme avant. L'horloge du VPS doit être à l'heure (codes de 30 s).
def ig_totp_secret(ig_cfg):
    return (os.environ.get("IG_TOTP_SECRET") or ig_cfg.get("totp_secret") or "").strip()


def ig_totp(secret, t=None, step=30, digits=6):
    """Code TOTP (HMAC-SHA1, 30 s, 6 chiffres) pour une clé base32."""
    cle = re.sub(r"[\s-]", "", secret).upper()
    cle = base64.b32decode(cle + "=" * (-len(cle) % 8))
    compteur = int((time.time() if t is None else t) // step)
    h = hmac.new(cle, struct.pack(">Q", compteur), hashlib.sha1).digest()
    o = h[-1] & 0x0F
    return str((struct.unpack(">I", h[o:o + 4])[0] & 0x7FFFFFFF) % (10 ** digits)).zfill(digits)


def ig_identifiants_refuses(msg):
    """Refus d'identifiants à la connexion (et non session expirée ou réseau)."""
    return bool(re.search(r"invalid-details|error\.security\.|account-(locked|disabled|suspended)", msg))



class IGClient:
    def __init__(self, cfg):
        self.cfg = cfg["ig"]
        self.cst = None
        self.xst = None
        self._auth_pause = 0.0   # pas de nouvel essai de connexion avant cette heure (identifiants refusés)

    def _request(self, path, method="GET", version="2", body=None, auth=True):
        headers = {
            "Accept": "application/json; charset=UTF-8",
            "X-IG-API-KEY": self.cfg["api_key"],
            "Version": version,
        }
        if auth:
            headers["CST"] = self.cst or ""
            headers["X-SECURITY-TOKEN"] = self.xst or ""
        data = json.dumps(body).encode() if body is not None else None
        if data is not None:
            headers["Content-Type"] = "application/json; charset=UTF-8"
        req = urllib.request.Request(IG_BASE + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:  # 30s : tolère un réseau lent
                return dict(r.headers), json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:300]
            raise RuntimeError(f"IG {method} {path} -> HTTP {e.code} : {detail}") from None

    def login(self):
        # Identifiants refusés récemment : on ne recontacte pas IG avant la fin de la pause (anti-blocage du compte).
        if time.time() < self._auth_pause:
            raise RuntimeError("Connexion IG en pause jusqu'à "
                               + datetime.fromtimestamp(self._auth_pause).strftime("%H:%M")
                               + " : identifiants refusés au dernier essai.")
        secret = ig_totp_secret(self.cfg)
        essais = 2 if secret else 1   # avec code : un 2e essai sur le code suivant (code déjà utilisé, horloge limite)
        for i in range(essais):
            pwd = self.cfg["password"]
            if secret:
                reste = 30 - time.time() % 30
                if reste < 3:              # code sur le point d'expirer : attendre le suivant
                    time.sleep(reste + 0.5)
                pwd += ig_totp(secret)
            try:
                hdrs, _ = self._request("/session", "POST", "2",
                                        {"identifier": self.cfg["username"], "password": pwd},
                                        auth=False)
                break
            except RuntimeError as e:
                if not ig_identifiants_refuses(str(e)):
                    raise
                if i + 1 < essais:
                    log.warning("IG refuse le code de double authentification, essai avec le code suivant…")
                    time.sleep(30 - time.time() % 30 + 1)
                    continue
                self._auth_pause = time.time() + 15 * 60
                conseil = (" Vérifier la clé IG_TOTP_SECRET et l'heure du VPS." if secret else
                           " Si la double authentification IG est activée, renseigner IG_TOTP_SECRET.")
                raise RuntimeError(f"IG refuse les identifiants ({e}).{conseil} Pause de 15 min.") from None
        self.cst = hdrs.get("CST") or hdrs.get("cst")
        self.xst = hdrs.get("X-SECURITY-TOKEN") or hdrs.get("x-security-token")
        if not self.cst or not self.xst:
            raise RuntimeError("Connexion IG : jetons CST/X-SECURITY-TOKEN absents.")
        log.info("Connecté à l'API IG.")

    def _authed(self, path, version="2"):
        """GET avec re-login automatique si la session a expiré.
        IG formule parfois une session expirée en 'api-key-invalid' (403) :
        on la traite comme une expiration → reconnexion immédiate + nouvel essai,
        de façon transparente (pas d'erreur remontée ni de notif)."""
        try:
            return self._request(path, version=version)[1]
        except RuntimeError as e:
            msg = str(e)
            if "client-token" in msg or "401" in msg or "api-key-invalid" in msg:
                log.info("Session IG à renouveler — reconnexion…")
                self.login()
                return self._request(path, version=version)[1]
            raise

    def positions(self):
        """Liste des positions ouvertes IG, normalisée."""
        body = self._authed("/positions", "2")
        out = {}
        for p in body.get("positions", []):
            pos, mkt = p.get("position", {}), p.get("market", {})
            deal_id = pos.get("dealId")
            if not deal_id:
                continue
            out[deal_id] = {
                "dealId": deal_id,
                "direction": pos.get("direction"),               # BUY / SELL
                "size": float(pos.get("size") or pos.get("dealSize") or 0),  # taille en CONTRATS IG (≠ €/point : cf ig_value_per_point)
                "level": float(pos.get("level") or 0),
                "epic": mkt.get("epic", ""),
                "name": mkt.get("instrumentName", ""),
                # cours du marché dans la MÊME réponse : sert au P&L latent du dashboard (live_push)
                "bid": _num(mkt.get("bid")),
                "offer": _num(mkt.get("offer")),
                # stop et objectif de la position (même réponse) : le dashboard dit si elle est « sécurisée »
                "stop": _num(pos.get("stopLevel")),
                "limit": _num(pos.get("limitLevel")),
                "trailing": _num(pos.get("trailingStopDistance")),
            }
        return out

    def equity(self):
        """Équité du compte de trading IG : le compte « préféré », sinon le mieux doté.
        (Un login IG peut porter plusieurs comptes, dont certains à 0.)"""
        body = self._authed("/accounts", "1")
        best = 0.0
        for acc in body.get("accounts", []):
            bal = acc.get("balance") or {}
            eq = float(bal.get("balance", 0)) + float(bal.get("profitLoss", 0))
            if acc.get("preferred") and eq > 0:
                return eq
            best = max(best, eq)
        if best <= 0:
            raise RuntimeError("Aucun compte IG avec une équité positive — vérifiez le compte.")
        return best


def ig_connect_retry(cfg, ig, state):
    """Connexion IG PATIENTE au démarrage : réessaie jusqu'à y arriver au lieu d'abandonner au
    1er échec (30/12/2026, 05:16 : VPS redémarré, réseau pas encore là, pont mort jusqu'à 11:42).
    Réseau ou IG indisponible : un essai toutes les 30 s, puis toutes les minutes.
    Identifiants REFUSÉS : 15 min entre les deux premiers essais puis 4 h, car IG bloque le compte
    après plusieurs refus. Le pont reste en vie pendant l'attente, la surveillance ne le relance donc
    pas (une relance oublierait la pause). Retourne le nombre de minutes d'attente (0 = tout de suite)."""
    debut = time.time()
    essais = refus = 0
    prevenu = False
    while True:
        signe_de_vie()
        essais += 1
        try:
            ig.login()
            log.info(f"Équité IG : {ig.equity():.2f} € — positions ouvertes : {len(ig.positions())}")
            break
        except Exception as e:
            pause = ig._auth_pause - time.time()
            if pause > 0:
                refus += 1
                attente = pause + 1 if refus <= 2 else 4 * 3600
            else:
                attente = 30 if essais <= 20 else 60
            if essais <= 3 or essais % 10 == 0 or pause > 0:
                log.error(f"Connexion IG impossible au démarrage (essai {essais}) : {e} "
                          f"Nouvel essai dans {attente / 60:.1f} min.")
            # Un hoquet isolé ne mérite pas d'alerte ; sans réseau elle échoue et sera retentée.
            if not prevenu and (pause > 0 or essais >= 3):
                prevenu = tg_alert(cfg, f"[!] Pont en attente : connexion IG impossible depuis "
                                        f"{datetime.fromtimestamp(debut):%H:%M}. Rien n'est répliqué, "
                                        f"il réessaie tout seul. {e}")
            heartbeat(cfg, state, event=f"connexion IG impossible : {e}", ok=False)
            fin = time.time() + attente
            while time.time() < fin:
                time.sleep(max(0.1, min(15, fin - time.time())))
                signe_de_vie()
                heartbeat(cfg, state, ok=False)
    if essais == 1:
        return 0
    minutes = max(1, round((time.time() - debut) / 60))
    log.info(f"IG joignable après {essais} essais ({minutes} min).")
    return minutes


# ══════════════════════════════════════════════════════════════════════════
# CÔTÉ MT5
# ══════════════════════════════════════════════════════════════════════════
try:
    if "--surveille" in sys.argv:
        raise ImportError   # la surveillance ne touche jamais à MT5
    import MetaTrader5 as mt5
except ImportError:
    mt5 = None


def mt5_connect(cfg, fatal=True):
    """Initialise/relance le terminal MT5 et vérifie le compte.
    fatal=True (démarrage) : arrête le pont en cas d'échec.
    fatal=False (reconnexion à chaud) : retourne None sans tuer le pont."""
    if mt5 is None:
        log.error("Module MetaTrader5 absent : pip install MetaTrader5")
        sys.exit(1)
    m = cfg["mt5"]
    kwargs = {}
    if m.get("terminal_path"):
        kwargs["path"] = m["terminal_path"]
    if m.get("password"):  # sinon : on s'attache au terminal déjà connecté
        kwargs.update(login=int(m["login"]), server=m["server"], password=m["password"])
    if not mt5.initialize(**kwargs):
        log.error(f"Échec connexion MT5 : {mt5.last_error()} — le terminal MT5 est-il lancé et connecté au compte {m['login']} ?")
        if fatal:
            sys.exit(1)
        return None
    info = mt5.account_info()
    if info is None or (m.get("login") and info.login != int(m["login"])):
        log.error(f"Terminal MT5 connecté au compte {getattr(info,'login','?')} au lieu de {m['login']}.")
        if fatal:
            sys.exit(1)
        return None
    log.info(f"Connecté à MT5 : compte {info.login} ({info.server}) — équité {info.equity:.2f} {info.currency}")
    return info


def mt5_connect_retry(cfg, state=None, attempts=5, delay=20):
    """Connexion MT5 PATIENTE, à utiliser au démarrage.

    Au redémarrage du VPS, la tâche planifiée part à l'ouverture de session pendant que
    MetaTrader 5 est encore en train de se lancer et de se connecter au compte. L'ancien
    code abandonnait dès le premier échec :
        08/09/2026 23:45:34  démarrage, IG OK
        08/09/2026 23:47:27  Échec connexion MT5 (-10003, "IPC initialize failed,
                             Pipe server didn't answer in 60 sec")  -> sys.exit(1)
    Le pont est resté mort toute la nuit et deux trades DAX du lendemain matin n'ont pas
    été répliqués. On patiente donc : mt5.initialize() met déjà ~60 s à échouer, donc
    5 tentatives espacées de 20 s couvrent environ 6 à 7 minutes de démarrage de MT5."""
    for i in range(1, attempts + 1):
        signe_de_vie()
        info = mt5_connect(cfg, fatal=False)
        if info is not None:
            if i > 1:
                log.info(f"MT5 disponible après {i} tentative(s).")
            return info
        if i < attempts:
            log.warning(f"MT5 pas encore prêt (tentative {i}/{attempts}) — nouvel essai dans {delay} s…")
            try:
                mt5.shutdown()
            except Exception:
                pass
            time.sleep(delay)
    # Echec definitif : on PREVIENT au lieu de mourir en silence (la tache lance pythonw.exe,
    # sans console : sans alerte ni battement, personne ne voit rien avant le lendemain).
    log.error(f"MT5 injoignable après {attempts} tentatives — arrêt du pont.")
    tg_alert(cfg, f"[!] Pont NON démarré : MT5 injoignable après {attempts} tentatives. "
                  f"Vérifie que MetaTrader 5 est lancé et connecté au compte {cfg['mt5']['login']}.")
    if state is not None:
        heartbeat(cfg, state, event="MT5 injoignable au démarrage", ok=False, force=True)
    sys.exit(1)


def mt5_alive():
    """True si le terminal MT5 répond et reste connecté au compte."""
    try:
        return mt5 is not None and mt5.account_info() is not None
    except Exception:
        return False


def resolve_symbol(patterns):
    """Trouve le symbole MT5 Darwinex correspondant (ex. NDX / GER40)."""
    all_syms = [s.name for s in (mt5.symbols_get() or [])]
    for pat in patterns:
        for name in all_syms:
            if pat.upper() in name.upper():
                mt5.symbol_select(name, True)
                return name
    return None


def euro_per_point_per_lot(symbol):
    """Valeur (devise du compte) d'1 point de l'indice pour 1 lot."""
    si = mt5.symbol_info(symbol)
    if si is None or si.trade_tick_size == 0:
        return None
    return si.trade_tick_value / si.trade_tick_size


def compute_volume(symbol, ig_size_eur_pt, ig_equity, mt5_equity, risk_cfg):
    """Même €/point qu'IG, à l'échelle de l'équité MT5 (réinvestissement)."""
    eppl = euro_per_point_per_lot(symbol)
    if not eppl or ig_equity <= 0:
        return None
    target_eur_pt = ig_size_eur_pt * (mt5_equity / ig_equity)
    vol = target_eur_pt / eppl
    si = mt5.symbol_info(symbol)
    step = si.volume_step or 0.01
    vol = max(si.volume_min, min(round(vol / step) * step, si.volume_max,
                                 risk_cfg.get("max_volume_lots", 100)))
    return round(vol, 2)


def mt5_open(symbol, direction, volume, stop_pct, dry_run, deal_id):
    """Ouvre la position sur MT5. Retourne (ticket, err, prix_exécution_réel).
    Le prix d'exécution est celui du compte Darwinex (pas IG) — c'est lui qu'on
    affiche, pour être cohérent avec le prix d'entrée montré à la clôture."""
    tick = mt5.symbol_info_tick(symbol)
    if tick is None:
        return None, f"Pas de cotation pour {symbol}", None
    buy = direction == "BUY"
    price = tick.ask if buy else tick.bid
    sl = price * (1 - stop_pct / 100) if buy else price * (1 + stop_pct / 100)
    si = mt5.symbol_info(symbol)
    sl = round(sl, si.digits)
    if dry_run:
        log.info(f"[DRY-RUN] OUVERTURE {symbol} {direction} vol={volume} @~{price} SL={sl}")
        return -1, None, price
    req = {
        "action": mt5.TRADE_ACTION_DEAL,
        "symbol": symbol,
        "volume": volume,
        "type": mt5.ORDER_TYPE_BUY if buy else mt5.ORDER_TYPE_SELL,
        "deviation": 50,
        "sl": sl,
        "magic": MAGIC,
        # dealId en commentaire à titre indicatif seulement : le serveur MT5 peut
        # le TRONQUER (Darwinex coupe à ~16 car.). L'appariement fait foi via le
        # fichier d'état (dealId complet -> ticket), jamais via ce commentaire.
        "comment": str(deal_id)[:31],
        "type_filling": mt5.ORDER_FILLING_FOK,
    }
    res = mt5.order_send(req)
    if res is None:
        return None, f"order_send None : {mt5.last_error()}", None
    if res.retcode == mt5.TRADE_RETCODE_INVALID_FILL:  # certains serveurs exigent IOC
        req["type_filling"] = mt5.ORDER_FILLING_IOC
        res = mt5.order_send(req)
    if res.retcode != mt5.TRADE_RETCODE_DONE:
        return None, f"retcode={res.retcode} {res.comment}", None
    return res.order, None, res.price


def mt5_close(ticket, dry_run):
    """Ferme la position MT5 et retourne (ok, err, info).
    info = {pnl, pct, price_open, price_close, currency, volume, direction} pour la notif."""
    if dry_run:
        log.info(f"[DRY-RUN] FERMETURE ticket {ticket}")
        return True, None, None
    pos = next((p for p in (mt5.positions_get() or []) if p.ticket == ticket), None)
    if pos is None:
        return True, None, None  # déjà fermée (stop touché ?) — rien à faire
    tick = mt5.symbol_info_tick(pos.symbol)
    acc = mt5.account_info()
    is_buy = pos.type == mt5.POSITION_TYPE_BUY
    # P&L latent juste avant la clôture au marché ≈ P&L réalisé (à un demi-spread près)
    pnl = float(pos.profit)
    equity = float(acc.equity) if acc else 0.0
    base = equity - pnl  # capital hors ce trade
    info = {
        "pnl": pnl,
        "pct": (pnl / base * 100) if base else 0.0,
        "price_open": pos.price_open,
        "price_close": (tick.bid if is_buy else tick.ask) if tick else None,
        "currency": acc.currency if acc else "",
        "volume": pos.volume,
        "direction": "BUY" if is_buy else "SELL",
    }
    req = {
        "action": mt5.TRADE_ACTION_DEAL,
        "symbol": pos.symbol,
        "volume": pos.volume,
        "type": mt5.ORDER_TYPE_SELL if is_buy else mt5.ORDER_TYPE_BUY,
        "position": ticket,
        "deviation": 50,
        "magic": MAGIC,
        "comment": "IG close",
        "type_filling": mt5.ORDER_FILLING_FOK,
    }
    res = mt5.order_send(req)
    if res is not None and res.retcode == mt5.TRADE_RETCODE_INVALID_FILL:
        req["type_filling"] = mt5.ORDER_FILLING_IOC
        res = mt5.order_send(req)
    if res is None or res.retcode != mt5.TRADE_RETCODE_DONE:
        return False, f"échec fermeture {ticket} : {getattr(res,'retcode','?')} {getattr(res,'comment','')}", None
    return True, None, info


def mt5_bridge_positions():
    """Positions MT5 ouvertes par le pont (identifiées par le MAGIC), indexées par
    ticket. Le commentaire (dealId, potentiellement tronqué) n'est qu'indicatif —
    sert uniquement au ré-appariement de secours si le fichier d'état est perdu."""
    out = {}
    for p in mt5.positions_get() or []:
        if p.magic == MAGIC:
            out[p.ticket] = {"comment": p.comment, "symbol": p.symbol,
                             "type": p.type, "volume": p.volume}
    return out


# ══════════════════════════════════════════════════════════════════════════
# MAPPING INSTRUMENT
# ══════════════════════════════════════════════════════════════════════════
def classify(ig_pos):
    """NASDAQ / DAX / None à partir de l'epic ou du nom IG."""
    hay = (ig_pos["epic"] + " " + ig_pos["name"]).upper()
    if "NASDAQ" in hay or "US TECH" in hay or "USTECH" in hay:
        return "NASDAQ"
    if "DAX" in hay or "GERMANY 40" in hay or "GER40" in hay:
        return "DAX"
    return None


def ig_value_per_point(name, kind, cfg):
    """Valeur (devise IG) d'1 point pour 1 CONTRAT IG.

    IG renvoie la taille de position en contrats, or 1 contrat ne vaut pas
    toujours 1 €/point selon l'instrument :
        « US Tech 100 au comptant (1€) »  -> 1   (NASDAQ : contrats == €/point)
        « Allemagne 40 au comptant (5€) » -> 5   (DAX : 1 contrat = 5 €/point)
    Sans cette conversion, le DAX était sous-dimensionné d'un facteur 5 sur MT5.

    Priorité :
      1. override explicite config (mapping.<kind>.ig_value_per_point)
      2. parsing du nom IG « (5€) » / « (1€) »
      3. repli 1.0 (comportement historique, correct pour le NASDAQ 1€)."""
    over = (cfg.get("mapping", {}).get(kind) or {}).get("ig_value_per_point")
    if over:
        return float(over)
    m = re.search(r"\(\s*([\d]+(?:[.,][\d]+)?)\s*[€$£]\s*\)", name or "")
    if m:
        return float(m.group(1).replace(",", "."))
    return 1.0


def instrument_display(symbol_or_kind):
    """(drapeau, nom lisible) pour les notifs Telegram, à partir du kind
    (NASDAQ/DAX) ou du symbole MT5 (NDX/GDAXI)."""
    s = (symbol_or_kind or "").upper()
    if "NDX" in s or "NASDAQ" in s:
        return "🇺🇸", "NASDAQ"
    if "GDAXI" in s or "DAX" in s:
        return "🇩🇪", "DAX 40"
    return "", str(symbol_or_kind)


def _num(v):
    """Nombre ou None, sans jamais lever : un cours illisible ne doit pas casser la lecture des positions."""
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def live_push(cfg, ig_pos):
    """P&L latent des positions IG ouvertes -> Firebase (FB_LIVE_PATH), pour le dashboard.
    Données déjà en mémoire (réponse /positions du cycle) : AUCUNE requête IG. Au plus une écriture
    toutes les LIVE_SECONDS tant qu'une position est ouverte, puis une seule « aucune position ».
    Ne lève JAMAIS : la réplication passe avant l'affichage."""
    global _last_live, _live_open, _live_retry
    try:
        now = time.time()
        if now < _live_retry:
            return                                          # Firebase injoignable : on attend
        rows = []
        for p in ig_pos.values():
            kind = classify(p)
            bid, offer, lvl, size = p.get("bid"), p.get("offer"), p.get("level"), p.get("size")
            if kind is None or bid is None or offer is None or not lvl or not size:
                continue
            buy = p.get("direction") == "BUY"
            sortie = bid if buy else offer                  # cours auquel la position se fermerait
            pts = (sortie - lvl) if buy else (lvl - sortie)
            vpp = ig_value_per_point(p.get("name"), kind, cfg)
            row = {"kind": kind, "direction": p.get("direction"), "size": size, "level": lvl,
                   "exit": sortie, "points": round(pts, 1), "pnl": round(pts * size * vpp, 2)}
            stop = p.get("stop")
            if stop:
                # points garantis si le stop est touché : > 0 position SÉCURISÉE, 0 point mort, < 0 risque restant
                garanti = (stop - lvl) if buy else (lvl - stop)
                row.update({"stop": stop, "secured": round(garanti, 1), "securedEur": round(garanti * size * vpp, 2)})
            if p.get("limit"):
                row["limit"] = p["limit"]
            if p.get("trailing"):
                row["trailing"] = p["trailing"]
            rows.append(row)
        if rows:
            if now - _last_live < LIVE_SECONDS:
                return
        elif not _live_open and _last_live:
            return                                          # « aucune position » déjà publié
        ok = fb_write(cfg, FB_LIVE_PATH, {"at": datetime.now().astimezone().isoformat(timespec="seconds"),
                                          "positions": rows, "pnl": round(sum(r["pnl"] for r in rows), 2)},
                      timeout=2)
        if ok:
            _last_live, _live_open = now, bool(rows)
        else:
            _live_retry = now + 60      # ne jamais ralentir la réplication : un essai par minute au plus

    except Exception as e:
        log.debug(f"live_push : {e}")


# ══════════════════════════════════════════════════════════════════════════
# CŒUR : un cycle de synchronisation
# ══════════════════════════════════════════════════════════════════════════
def sync_cycle(cfg, ig, state, symbols):
    ig_pos = ig.positions()
    live_push(cfg, ig_pos)          # P&L latent pour le dashboard (aucune requête IG, n'échoue jamais)
    known = state["map"]

    # 1) OUVERTURES : positions IG sans miroir MT5
    for deal_id, p in ig_pos.items():
        if deal_id in known:
            continue
        kind = classify(p)
        if kind is None:
            log.info(f"Position IG ignorée (instrument hors périmètre) : {p['name']}")
            known[deal_id] = {"ticket": None, "ignored": True}
            continue
        symbol = symbols.get(kind)
        if not symbol:
            log.error(f"Pas de symbole MT5 pour {kind} — position {deal_id} non répliquée.")
            continue
        ig_eq = ig.equity()
        mt5_eq = mt5.account_info().equity
        vpp = ig_value_per_point(p["name"], kind, cfg)   # €/point pour 1 contrat IG
        ig_eur_pt = p["size"] * vpp                       # vraie taille IG en €/point
        vol = compute_volume(symbol, ig_eur_pt, ig_eq, mt5_eq, cfg["risk"])
        if not vol:
            log.error(f"Volume incalculable pour {deal_id} ({symbol}).")
            continue
        ticket, err, exec_price = mt5_open(symbol, p["direction"], vol,
                                           cfg["risk"]["catastrophe_stop_pct"], cfg["dry_run"], deal_id)
        if err:
            log.error(f"OUVERTURE ÉCHOUÉE {symbol} {p['direction']} : {err}")
            tg_alert(cfg, f"[ERREUR] Échec ouverture {symbol} {p['direction']} ({err})")
            continue
        known[deal_id] = {"ticket": ticket, "symbol": symbol, "volume": vol, "ig_size": p["size"]}
        save_state(state)
        entree = exec_price or p["level"]  # prix d'entrée Darwinex réel (cohérent avec la clôture)
        log.info(f"[OUVERT] {symbol} {p['direction']} vol={vol} @ {entree} "
                 f"(IG @ {p['level']} · {p['size']}c × {vpp:g} = {ig_eur_pt:g} €/pt)")
        note_event(f"ouverture {symbol} {p['direction']} vol={vol}")
        sens = "⬆️ ACHAT" if p["direction"] == "BUY" else "⬇️ VENTE"
        flag, name = instrument_display(kind)
        tg_alert(cfg, f"{flag} {name}  {sens}\n{vol} lot · entrée {entree}")

    # 2) FERMETURES : miroirs dont la position IG a disparu
    for deal_id in [d for d in list(known) if d not in ig_pos]:
        entry = known.pop(deal_id)
        save_state(state)
        if entry.get("ignored") or entry.get("ticket") is None:
            continue
        if entry.get("ticket") == -1:  # position suivie à blanc (dry-run)
            msg = f"[FERME] [DRY-RUN] Fermé {entry.get('symbol')} vol={entry.get('volume')} (IG {deal_id} clôturé)"
            log.info(msg)
            tg_alert(cfg, msg)
            continue
        ok, err, info = mt5_close(entry["ticket"], cfg["dry_run"])
        if ok:
            sym, vol = entry["symbol"], entry["volume"]
            if info and info.get("pnl") is not None:
                pnl, cur, pct = info["pnl"], info["currency"], info["pct"]
                gain = pnl >= 0
                # Points gagnés/perdus (signe = sens du résultat : + = gain)
                pts = None
                po, pc = info.get("price_open"), info.get("price_close")
                if po and pc:
                    pts = (pc - po) if info["direction"] == "BUY" else (po - pc)
                pts_txt = f", {pts:+.1f} pts" if pts is not None else ""
                # console (texte simple, lisible dans voir_pont.bat)
                log.info(f"[FERME] {sym} vol={vol} PnL={pnl:+.0f} {cur} ({pct:+.2f}%{pts_txt}) (IG {deal_id})")
                note_event(f"fermeture {sym} PnL {pnl:+.0f} {cur} ({pct:+.2f} %)")
                # Telegram : gros emoji de couleur + montant en GRAS (lisible sur fond sombre)
                head = "🟢 GAIN" if gain else "🔴 PERTE"
                flag, name = instrument_display(sym)
                detail = ""
                if po and pc:
                    detail = f"\n{info['direction']} {vol} lot · {po} → {pc}  (<b>{pts:+.1f} pts</b>)"
                tg_alert(cfg,
                         f"{head} — {flag} <b>{name}</b> clôturé\n"
                         f"{head[0]} <b>{pnl:+.0f} {cur}</b>   (<b>{pct:+.2f} %</b>){detail}",
                         parse_mode="HTML")
            else:
                log.info(f"[FERME] {sym} vol={vol} (IG {deal_id} clôturé)")
                tg_alert(cfg, f"[FERME] {sym} clôturé")
        else:
            log.error(err)
            tg_alert(cfg, f"[ERREUR] {err} — FERMEZ MANUELLEMENT sur MT5 !")
            known[deal_id] = entry  # on réessaiera au prochain cycle
            save_state(state)


def reconcile_at_startup(cfg, ig, state, symbols):
    """Aligne état / MT5 / IG après un (re)démarrage.

    Source de vérité = le fichier d'état (dealId IG complet -> ticket MT5).
    Chaque position suivie est vérifiée par son TICKET — jamais par le commentaire
    MT5, que le serveur Darwinex tronque à ~16 car. (sinon l'appariement casse et
    une position est fermée à tort)."""
    open_tickets = {p.ticket for p in (mt5.positions_get() or [])}
    ig_pos = ig.positions()

    # Secours : fichier d'état perdu mais des miroirs existent sur MT5 → on les
    # ré-apparie aux positions IG par (instrument, sens), pas par le commentaire.
    if not state["map"]:
        orphans = mt5_bridge_positions()  # {ticket: info}
        sym2kind = {v: k for k, v in symbols.items() if v}
        used = set()
        for deal_id, p in ig_pos.items():
            want_type = 0 if p["direction"] == "BUY" else 1
            kind = classify(p)
            for tk, info in orphans.items():
                if tk in used:
                    continue
                if sym2kind.get(info["symbol"]) == kind and info["type"] == want_type:
                    state["map"][deal_id] = {"ticket": tk, "symbol": info["symbol"],
                                             "volume": info["volume"], "ig_size": p["size"]}
                    used.add(tk)
                    log.warning(f"État perdu — miroir ré-apparié par instrument/sens : {deal_id} -> ticket {tk}.")
                    break
        for tk, info in orphans.items():
            if tk not in used:
                log.warning(f"Position MT5 orpheline (ticket {tk}, {info['symbol']}) sans correspondance IG — laissée OUVERTE (à vérifier).")

    # Vérifie chaque position suivie par son TICKET (et non le commentaire)
    for deal_id in list(state["map"]):
        e = state["map"][deal_id]
        tk = e.get("ticket")
        if e.get("ignored") or tk in (None, -1):
            # entrée « à blanc » : ne la garder que si la position IG existe encore
            if deal_id not in ig_pos:
                del state["map"][deal_id]
            continue
        if tk not in open_tickets:
            log.warning(f"Miroir MT5 {deal_id} (ticket {tk}) absent — stop touché pendant l'arrêt ? Entrée purgée.")
            del state["map"][deal_id]

    # Adoption à blanc : une position IG déjà ouverte AVANT que le pont ne la
    # réplique (aucun miroir MT5) n'est PAS convertie — entrer en cours de route à
    # un prix décalé fausserait le miroir. Seules les positions qui APPARAISSENT
    # pendant que le pont tourne sont répliquées.
    for deal_id, p in ig_pos.items():
        if deal_id not in state["map"]:
            state["map"][deal_id] = {"ticket": None, "adopted": True}
            log.info(f"Position IG préexistante {deal_id} ({p['name']}) adoptée à blanc — non répliquée.")

    save_state(state)
    sync_cycle(cfg, ig, state, symbols)
    log.info("Réconciliation de démarrage terminée.")


def eod_failsafe(cfg, ig, state):
    """22:05 : tout miroir MT5 encore ouvert dont la position IG a disparu est fermé.
    Basé sur le fichier d'état (dealId complet) + vérif par ticket — jamais sur le
    commentaire MT5 (tronquable)."""
    ig_pos = ig.positions()
    open_tickets = {p.ticket for p in (mt5.positions_get() or [])}
    for deal_id in list(state["map"]):
        e = state["map"][deal_id]
        tk = e.get("ticket")
        if e.get("ignored") or tk in (None, -1):
            continue
        if deal_id not in ig_pos and tk in open_tickets:
            log.warning(f"FAILSAFE EOD : fermeture du miroir orphelin {deal_id} (ticket {tk})")
            ok, err, _ = mt5_close(tk, cfg["dry_run"])
            tg_alert(cfg, f"[NUIT] Failsafe 22h05 : miroir orphelin {deal_id} fermé" if ok else f"[ERREUR] Failsafe : {err}")
            state["map"].pop(deal_id, None)
    save_state(state)


# ══════════════════════════════════════════════════════════════════════════
# SURVEILLANCE (tâche PontDarwinexVeille, toutes les 2 min : --surveille)
# ══════════════════════════════════════════════════════════════════════════
# Ne lit ni IG ni MT5 et n'envoie aucun ordre : elle relance seulement la tâche du pont.
# Relancer est sans danger pour les positions : les miroirs sont suivis par ticket dans le fichier
# d'état, et une position IG ouverte pendant l'arrêt est adoptée à blanc (jamais de doublon).
def verrou_tenu():
    """True si un pont tient le verrou anti-doublon."""
    if sys.platform != "win32":
        return False
    import ctypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenMutexW.restype = ctypes.c_void_p
    k.CloseHandle.argtypes = [ctypes.c_void_p]
    h = k.OpenMutexW(0x00100000, False, MUTEX_NAME)   # SYNCHRONIZE
    if h:
        k.CloseHandle(h)
        return True
    return ctypes.get_last_error() == 5               # accès refusé = il existe


def age_signe_de_vie():
    """Secondes depuis le dernier signe de vie, ou None si le pont n'en a jamais écrit."""
    try:
        return max(0.0, time.time() - ALIVE_FILE.stat().st_mtime)
    except OSError:
        return None


def _schtasks(action):
    """schtasks /Run ou /End sur la tâche du pont. Retourne le code de sortie (0 = OK)."""
    return subprocess.run(["schtasks", action, "/TN", TASK_NAME], capture_output=True, timeout=30,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).returncode


def _tuer_pont():
    """Pont figé que /End n'a pas arrêté (lancé à la main) : termine SON processus et lui seul."""
    sans_fenetre = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        pid = int(ALIVE_FILE.read_text(encoding="ascii").strip())
        r = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                           capture_output=True, timeout=30, creationflags=sans_fenetre)
        if r.stdout.lower().lstrip().startswith(b'"python'):
            subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True, timeout=30,
                           creationflags=sans_fenetre)
    except Exception as e:
        log.error(f"[SURVEILLANCE] Arrêt du pont figé impossible : {e}")


def etat_pont():
    """'ok', 'mort', 'fige' ou 'attendre' (vient de s'arrêter ou de démarrer : on verra au prochain passage)."""
    verrou, age = verrou_tenu(), age_signe_de_vie()
    if verrou:
        # age None : pont d'une version antérieure, sans signe de vie. On ne le juge pas.
        return "fige" if age is not None and age >= FROZEN_SECONDS else "ok"
    return "attendre" if age is not None and age < FRESH_SECONDS else "mort"


def surveiller(cfg):
    if PAUSE_FILE.exists():
        return
    try:
        mem = json.loads(WATCH_FILE.read_text(encoding="utf-8"))
    except Exception:
        mem = {}
    n, derniere = mem.get("relances", 0), mem.get("derniere", 0)
    avant = dict(mem)

    def alerter(msg):
        mem["alerte"] = None if tg_alert(cfg, msg) else msg   # sans réseau : renvoyée au prochain passage

    def memoriser():
        if mem != avant:
            WATCH_FILE.write_text(json.dumps(mem, ensure_ascii=False), encoding="utf-8")

    if mem.get("alerte"):
        alerter(mem["alerte"])
    etat = etat_pont()
    if etat == "ok" and n and time.time() - derniere > 900:
        mem["relances"] = n = 0
    # Relances espacées si elles échouent : tout de suite, puis 5, 10, 20, 40 min, puis 1 h.
    trop_tot = n > 0 and time.time() - derniere < min(300 * 2 ** (n - 1), 3600)
    if etat not in ("mort", "fige") or trop_tot:
        memoriser()
        return
    # Second avis : pont en plein démarrage, ou VPS qui sort de veille.
    time.sleep(60 if etat == "fige" else 20)
    if etat_pont() != etat or PAUSE_FILE.exists():
        memoriser()
        return

    try:
        depuis = f"{datetime.fromtimestamp(ALIVE_FILE.stat().st_mtime):%d/%m à %H:%M}"
    except OSError:
        depuis = "inconnu"
    quoi = "figé" if etat == "fige" else "arrêté"
    log.warning(f"[SURVEILLANCE] Pont {quoi} (dernier signe de vie : {depuis}). Relance n°{n + 1}.")
    if etat == "fige":
        _schtasks("/End")
        time.sleep(5)
        if verrou_tenu():
            _tuer_pont()
            time.sleep(3)
    lance = _schtasks("/Run") == 0
    mem["relances"], mem["derniere"] = n + 1, time.time()
    if not lance:
        log.error(f"[SURVEILLANCE] La tâche {TASK_NAME} n'a pas pu être lancée (absente ou désactivée).")
    if n == 0:
        suite = ("Je l'ai relancé." if lance else
                 "Relance automatique impossible : double-clique sur start_pont.bat sur le VPS.")
        alerter(f"[!] Pont {quoi}, dernier signe de vie le {depuis}. {suite}\n"
                f"Une position IG ouverte pendant l'arrêt n'est pas copiée sur Darwinex : vérifie.")
    elif n == 2:
        alerter("[!] Le pont ne redémarre pas malgré 3 relances. Je continue d'essayer, au plus une fois "
                "par heure. Regarde le journal avec voir_pont.bat sur le VPS.")
    memoriser()


# ══════════════════════════════════════════════════════════════════════════
# BOUCLE PRINCIPALE
# ══════════════════════════════════════════════════════════════════════════
def in_window(cfg, now=None):
    # 24/7 : une position ouverte peut être fermée par IG à TOUTE heure (nuit,
    # week-end, jour férié — ex. clôture à minuit). Le pont doit donc surveiller
    # en permanence pour répliquer la fermeture sans attendre. L'ancienne fenêtre
    # 7h25-22h20 faisait dormir le pont et retardait ces clôtures de plusieurs heures.
    if cfg.get("schedule", {}).get("always_on", True):
        return True
    now = now or datetime.now()
    if now.weekday() >= 5:
        return False
    start = dtime(*map(int, cfg["schedule"]["start"].split(":")))
    stop = dtime(*map(int, cfg["schedule"]["stop"].split(":")))
    return start <= now.time() <= stop


def main():
    cfg = load_config()
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    if mode == "--surveille":
        try:
            surveiller(cfg)
        except Exception as e:
            log.error(f"[SURVEILLANCE] {e}")
        return
    state = load_state()

    # Verrou anti-doublon (pas pour les diagnostics courts --selftest/--once)
    if mode not in ("--selftest", "--once"):
        if not acquire_single_instance():
            log.error("[STOP] Un autre pont tourne déjà — arrêt immédiat pour éviter les doubles positions.")
            sys.exit(3)  # code 3 = doublon : le lanceur .bat ne redémarre pas
        log.info("[VERROU] Verrou unique acquis — ce pont est le seul actif.")
        PAUSE_FILE.unlink(missing_ok=True)   # il démarre : la pause demandée par stop_pont.bat est finie

    log.info(f"=== Démarrage du pont (dry_run={cfg['dry_run']}) ===")
    ig = IGClient(cfg)
    attente_ig = 0
    if mode in ("--selftest", "--once"):   # diagnostics : un seul essai, l'erreur s'affiche
        ig.login()
        log.info(f"Équité IG : {ig.equity():.2f} € — positions ouvertes : {len(ig.positions())}")
    else:
        attente_ig = ig_connect_retry(cfg, ig, state)

    mt5_connect_retry(cfg, state)   # patiente : MT5 peut encore se lancer au boot du VPS
    symbols = {}
    for kind, mcfg in cfg["mapping"].items():
        sym = mcfg["mt5_symbol"] if mcfg.get("mt5_symbol") not in ("", "auto", None) \
            else resolve_symbol(mcfg["patterns"])
        if sym:
            mt5.symbol_select(sym, True)
            log.info(f"Mapping {kind} -> {sym} (1 pt/lot = {euro_per_point_per_lot(sym):.2f} {mt5.account_info().currency})")
        else:
            log.error(f"Symbole MT5 introuvable pour {kind} (patterns {mcfg['patterns']})")
        symbols[kind] = sym

    if mode == "--selftest":
        log.info("[OK] SELFTEST OK : IG joignable, MT5 connecté, symboles mappés. Aucun ordre envoyé.")
        return

    reconcile_at_startup(cfg, ig, state, symbols)
    if mode == "--once":
        return

    eod_done = None
    eod_t = dtime(*map(int, cfg["schedule"]["eod_sync"].split(":")))
    retard = (f" après {attente_ig} min d'attente d'IG. Une position ouverte entre-temps n'est pas copiée."
              if attente_ig else "")
    tg_alert(cfg, f"[OK] Pont démarré (dry_run={cfg['dry_run']}){retard}")
    heartbeat(cfg, state, event="démarrage du pont", force=True)

    was_in_window = True  # on vient de démarrer/réconcilier en fenêtre
    err_streak = 0        # erreurs consécutives (pour ne notifier que si ça persiste)
    while True:
        signe_de_vie()
        try:
            now = datetime.now()
            in_now = in_window(cfg, now)
            # Réveil : à l'entrée dans la fenêtre de trading (après la nuit/le week-end),
            # la session IG a pu expirer → on la rafraîchit avant de trader.
            if in_now and not was_in_window:
                log.info("Entrée en fenêtre de trading — rafraîchissement de la session IG.")
                try:
                    ig.login()
                except Exception as e:
                    log.warning(f"Re-login au réveil échoué (sera retenté) : {e}")
            was_in_window = in_now
            if in_now:
                # Garde-fou : si le terminal MT5 s'est fermé/déconnecté, le relancer
                # avant de trader (sinon le cycle échouerait).
                if not mt5_alive():
                    log.warning("MT5 ne répond plus — tentative de reconnexion…")
                    try:
                        mt5.shutdown()
                    except Exception:
                        pass
                    if mt5_connect(cfg, fatal=False):
                        for kind, sym in symbols.items():
                            if sym:
                                mt5.symbol_select(sym, True)
                        log.info("MT5 reconnecté.")
                        tg_alert(cfg, "[OK] MT5 reconnecté après une coupure.")
                    else:
                        log.error("Reconnexion MT5 impossible — nouvel essai au prochain cycle.")
                        tg_alert(cfg, "[!] MT5 injoignable — reconnexion en cours.")
                        time.sleep(30)
                        continue
                sync_cycle(cfg, ig, state, symbols)
                if now.time() >= eod_t and eod_done != now.date():
                    eod_failsafe(cfg, ig, state)
                    eod_done = now.date()
            err_streak = 0  # cycle réussi → on oublie les hoquets passés
            heartbeat(cfg, state)          # 1 écriture/min : le dashboard voit que le pont vit
            time.sleep(cfg.get("poll_seconds", 5))
        except KeyboardInterrupt:
            log.info("Arrêt demandé. Les stops catastrophe restent en place sur MT5.")
            heartbeat(cfg, state, event="arrêt manuel", ok=False, force=True)
            break
        except Exception as e:
            err_streak += 1
            log.error(f"Erreur boucle (#{err_streak}) : {e}")
            heartbeat(cfg, state, event=f"erreur (x{err_streak}) : {e}", ok=False, force=True)
            # Notif Telegram seulement si l'erreur PERSISTE (≥3 d'affilée) — évite
            # le spam pour un hoquet réseau isolé (timeout TLS, coupure brève…).
            if err_streak >= 3:
                indice = " (clé IG suspendue ?)" if "api-key-invalid" in str(e) else ""
                tg_alert(cfg, f"[!] Erreur persistante (x{err_streak}){indice} : {e}")
            time.sleep(15)
            try:
                ig.login()
            except Exception as e2:
                log.error(f"Re-login IG impossible : {e2}")
            try:  # rétablir aussi MT5 si c'est lui qui a lâché
                if not mt5_alive():
                    mt5.shutdown()
                    mt5_connect(cfg, fatal=False)
            except Exception as e3:
                log.error(f"Reconnexion MT5 impossible : {e3}")


if __name__ == "__main__":
    main()
