#!/usr/bin/env python3
"""url2speaker : relais URL -> UPnP, testé sur Audio Pro C10 MkII. N'importe quelle radio, stdlib uniquement.

GET /                      page de commande
GET /play?url=…&nom=…      joue un flux (http/https, .m3u/.pls résolus, HLS refusé)
GET /r/N                   joue le N-ième favori de radios.txt (à partir de 1)
GET /radios                favoris en JSON
GET /fav?nom=…&url=…       ajoute un favori      GET /unfav/N  le retire   GET /up/N  le remonte
GET /search?q=…            recherche dans radio-browser.info
GET /stop   /vol/N   /vol/up   /vol/down   /status

Réglages par variables d'environnement (ENCEINTE_IP obligatoire) : voir README.md.
"""
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.sax.saxutils import escape

VERSION = "0.3.0"


def _reseaux(texte):
    return [ipaddress.ip_network(c.strip()) for c in texte.split(",") if c.strip()]


# Enceinte visée par IP (prévoir un bail DHCP statique), ni mDNS ni SSDP.
ENCEINTE = os.environ.get("ENCEINTE_IP", "").strip()
try:
    # Ports UPnP essayés dans l'ordre : le second sert de repli.
    PORTS_UPNP = tuple(int(p) for p in os.environ.get("ENCEINTE_PORTS_UPNP", "49152,59152").split(","))
    ECOUTE = (os.environ.get("ENCEINTE_ECOUTE", "0.0.0.0"), int(os.environ.get("ENCEINTE_PORT", "8790")))
    # Réseaux servis (CIDR). Par défaut : réseaux privés et boucle locale ; tout le reste est refusé,
    # y compris les VPN en 100.64.0.0/10 (Tailscale).
    CLIENTS_AUTORISES = _reseaux(
        os.environ.get("ENCEINTE_CLIENTS") or "10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,127.0.0.0/8")
except ValueError as e:
    sys.exit(f"url2speaker : réglage invalide : {e}")
PAS_VOLUME = 5
# Liste blanche facultative de l'en-tête Host (anti-rebinding), ex. « 192.168.1.10:8790,localhost:8790 ».
HOTES = {h.strip().lower() for h in os.environ.get("ENCEINTE_HOTES", "").split(",") if h.strip()}
# Sous systemd (DynamicUser), l'état vit dans StateDirectory ; sinon à côté du script.
RADIOS = os.path.join(os.environ.get("STATE_DIRECTORY") or os.path.dirname(os.path.abspath(__file__)), "radios.txt")
ANNUAIRE = "https://all.api.radio-browser.info/json/stations/search"
UA = {"User-Agent": f"url2speaker/{VERSION}"}
VERROU = threading.Lock()
DERNIER = {}  # base(url) -> titre du dernier /play, pour /status hors favoris

SERVICES = {
    "AVTransport": os.environ.get("ENCEINTE_CHEMIN_AVTRANSPORT", "/upnp/control/rendertransport1"),
    "RenderingControl": os.environ.get("ENCEINTE_CHEMIN_RENDERINGCONTROL", "/upnp/control/rendercontrol1"),
}


class Refus(Exception):
    """Erreur de l'utilisateur (400), pas de l'enceinte (502)."""


def soap(service, action, **args):
    corps = "".join(f"<{k}>{v}</{k}>" for k, v in {"InstanceID": 0, **args}.items())
    urn = f"urn:schemas-upnp-org:service:{service}:1"
    env = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
        f'<u:{action} xmlns:u="{urn}">{corps}</u:{action}></s:Body></s:Envelope>'
    )
    entetes = {"Content-Type": 'text/xml; charset="utf-8"', "SOAPACTION": f'"{urn}#{action}"'}
    for i, port in enumerate(PORTS_UPNP):
        req = urllib.request.Request(f"http://{ENCEINTE}:{port}{SERVICES[service]}", data=env.encode(), headers=entetes)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.read().decode(errors="replace")
        except urllib.error.HTTPError:
            raise  # l'enceinte a répondu (faute SOAP) : pas de repli
        except OSError:
            if i == len(PORTS_UPNP) - 1:
                raise


def champ(xml, nom):
    m = re.search(f"<{nom}>(.*?)</{nom}>", xml, re.S)
    return m.group(1) if m else None


def base(url):
    """Clé de comparaison d'un flux : sans schéma ni / final. La query compte (ex. ?id=1 et ?id=2)."""
    return re.sub(r"^https?://", "", url).rstrip("/")


# --- garde-fous G1–G6 : ce que le relais télécharge lui-même ---
MAX_REDIRECTIONS = 3
MAX_PROFONDEUR = 2        # playlists imbriquées
MAX_PLAYLIST = 64 * 1024  # octets lus par playlist
BUDGET_S = 10             # pour toute la résolution
MAX_ANNUAIRE = 1024 * 1024
REFUS_PLAYLIST = "playlist refusée ou injoignable"


class Bloque(Exception):
    """Refus interne : toujours rendu par le même message (G3)."""


def _adresses(hote, port):
    """Toutes les adresses du nom (point de substitution des tests)."""
    return [i[4][0] for i in socket.getaddrinfo(hote, port, type=socket.SOCK_STREAM)]


def _cible(ip):
    """Adresse effectivement contactée (point de substitution des tests)."""
    return ip


def _globale(ip):
    a = ipaddress.ip_address(ip.split("%")[0])
    if a.version == 6 and a.ipv4_mapped:
        a = a.ipv4_mapped
    return a.is_global and not a.is_multicast


def ip_validee(hote, port):
    """G2 : toutes les adresses doivent être globales ; renvoie celle à épingler (IPv4 d'abord)."""
    try:
        ips = _adresses(hote, port)
    except (OSError, UnicodeError):
        raise Bloque()
    if not ips or not all(_globale(ip) for ip in ips):
        raise Bloque()
    return sorted(ips, key=lambda ip: ":" in ip)[0]


class _HTTPEpingle(http.client.HTTPConnection):
    def __init__(self, ip, hote, port, timeout):
        super().__init__(hote, port, timeout=timeout)
        self._ip = ip
        self.brut = None

    def connect(self):
        self.brut = self.sock = socket.create_connection((_cible(self._ip), self.port), self.timeout)


class _HTTPSEpingle(http.client.HTTPSConnection):
    def __init__(self, ip, hote, port, timeout):
        super().__init__(hote, port, timeout=timeout, context=ssl.create_default_context())
        self._ip = ip
        self.brut = None

    def connect(self):
        self.brut = socket.create_connection((_cible(self._ip), self.port), self.timeout)
        self.sock = self._context.wrap_socket(self.brut, server_hostname=self.host)  # SNI + certificat sur le nom


def _couper(conn):
    # http.client lâche conn.sock quand la réponse ferme la connexion : on garde la socket brute.
    brut = getattr(conn, "brut", None)
    if brut is not None:
        try:
            brut.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


def telecharger(url, fin, limite=MAX_PLAYLIST):
    """GET borné : http(s) à chaque saut (G1), IP validée puis épinglée (G2), budget et taille (G4)."""
    for _ in range(MAX_REDIRECTIONS + 1):
        u = urllib.parse.urlsplit(url)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise Bloque()
        try:
            port = u.port or (443 if u.scheme == "https" else 80)
        except ValueError:
            raise Bloque()
        ip = ip_validee(u.hostname, port)
        reste = fin - time.monotonic()
        if reste <= 0:
            raise Bloque()
        classe = _HTTPSEpingle if u.scheme == "https" else _HTTPEpingle
        conn = classe(ip, u.hostname, port, timeout=reste)
        minuteur = threading.Timer(reste, _couper, (conn,))  # échéance dure, même octet par octet
        minuteur.daemon = True
        minuteur.start()
        try:
            conn.request("GET", (u.path or "/") + (f"?{u.query}" if u.query else ""), headers=UA)
            r = conn.getresponse()
            if r.status in (301, 302, 303, 307, 308):
                loc = r.getheader("Location")
                if not loc:
                    raise Bloque()
                url = urllib.parse.urljoin(url, loc)
                continue
            if r.status != 200:
                raise Bloque()
            morceaux, total = [], 0
            while total < limite:
                if time.monotonic() > fin:
                    raise Bloque()
                bloc = r.read(min(16384, limite - total))
                if not bloc:
                    break
                morceaux.append(bloc)
                total += len(bloc)
            if time.monotonic() > fin:  # coupé par le minuteur : pas de contenu partiel
                raise Bloque()
            return b"".join(morceaux)
        finally:
            minuteur.cancel()
            conn.close()
    raise Bloque()  # trop de redirections


def _http_s(url):
    u = urllib.parse.urlsplit(url or "")
    return u.scheme in ("http", "https") and bool(u.netloc)


def resoudre(url, profondeur=0, fin=None):
    """Valide l'URL ; une playlist .m3u/.pls est remplacée par son premier flux.
    L'URL finale passée à l'enceinte n'est contrôlée qu'en schéma (G5)."""
    if not _http_s(url):
        raise Refus("URL http(s) attendue")
    chemin = urllib.parse.urlsplit(url).path.lower()
    if chemin.endswith(".m3u8"):
        raise Refus("flux HLS (.m3u8) non lu par l'enceinte en UPnP")
    if not chemin.endswith((".m3u", ".pls")):
        return url
    fin = fin or time.monotonic() + BUDGET_S
    if profondeur >= MAX_PROFONDEUR:
        raise Refus(REFUS_PLAYLIST)
    try:
        texte = telecharger(url, fin).decode(errors="replace")
    except Exception:  # Bloque, réseau, TLS, HTTP : un seul message, sans détail (G3)
        raise Refus(REFUS_PLAYLIST)
    m = re.search(r"(?:^|=)(https?://\S+)", texte, re.M)
    if not m:
        raise Refus("playlist sans flux")
    return resoudre(m.group(1), profondeur + 1, fin)


def jouer(url, titre=None):
    url = resoudre(url)
    titre = titre or nom_de(url)
    didl = (
        '<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">'
        f'<item id="0" parentID="-1" restricted="1"><dc:title>{escape(titre)}</dc:title>'
        "<upnp:class>object.item.audioItem.audioBroadcast</upnp:class>"
        f'<res protocolInfo="http-get:*:*:*">{escape(url)}</res></item></DIDL-Lite>'
    )
    soap("AVTransport", "SetAVTransportURI", CurrentURI=escape(url), CurrentURIMetaData=escape(didl))
    soap("AVTransport", "Play", Speed=1)
    DERNIER.clear()
    DERNIER[base(url)] = titre
    return {"ok": True, "titre": titre, "url": url}


# --- favoris : radios.txt, « nom<TAB>url » par ligne, # = commentaire ---

def favoris():
    try:
        with open(RADIOS, encoding="utf-8") as f:
            lignes = [l.rstrip("\n") for l in f]
    except FileNotFoundError:
        return []
    out = []
    for l in lignes:
        if l.strip() and not l.lstrip().startswith("#") and "\t" in l:
            nom, url = l.split("\t", 1)
            out.append({"nom": nom.strip(), "url": url.strip()})
    return out


def nom_de(url):
    return next((f["nom"] for f in favoris() if base(f["url"]) == base(url)), url)


def ajouter(nom, url):
    url = url.strip()
    if re.search(r"[\x00-\x1f\x7f]", url):  # un saut de ligne écrirait un second favori
        raise Refus("URL invalide")
    resoudre(url)  # refuse HLS / non-http avant d'écrire
    nom = re.sub(r"[\t\r\n]+", " ", nom)
    nom = re.sub(r"^[#\s]+", "", nom).strip() or url  # « # » en tête = commentaire à la relecture
    with VERROU:
        if any(base(f["url"]) == base(url) for f in favoris()):
            return {"ok": True, "deja": True}
        with open(RADIOS, "a+", encoding="utf-8") as f:
            f.seek(0)
            texte = f.read()  # laisse le curseur en fin de fichier
            fin = "" if not texte or texte.endswith("\n") else "\n"  # fichier édité à la main
            f.write(f"{fin}{nom}\t{url}\n")
    return {"ok": True, "n": len(favoris())}


def _editer(n, geste):
    """Applique geste(lignes, k_n, k_prec) au N-ième favori ; k = index de ligne dans le fichier."""
    with VERROU:
        try:
            with open(RADIOS, encoding="utf-8") as f:
                lignes = f.readlines()
        except FileNotFoundError:
            raise Refus("favori inconnu")
        if lignes and not lignes[-1].endswith("\n"):
            lignes[-1] += "\n"
        ks = [k for k, l in enumerate(lignes) if l.strip() and not l.lstrip().startswith("#") and "\t" in l]
        if not 1 <= n <= len(ks):
            raise Refus("favori inconnu")
        geste(lignes, ks[n - 1], ks[n - 2] if n > 1 else None)
        with open(RADIOS, "w", encoding="utf-8") as f:
            f.writelines(lignes)
    return {"ok": True}


def retirer(n):
    return _editer(n, lambda l, k, _: l.pop(k))


def monter(n):
    def geste(l, k, prec):
        if prec is not None:
            l[k], l[prec] = l[prec], l[k]
    return _editer(n, geste)


def favori(n):
    fav = favoris()
    if not 1 <= n <= len(fav):
        raise Refus("favori inconnu")
    return fav[n - 1]


def chercher(q):
    if not q.strip():
        return []
    params = urllib.parse.urlencode(
        {"name": q, "limit": 30, "hidebroken": "true", "order": "clickcount", "reverse": "true"}
    )
    with urllib.request.urlopen(urllib.request.Request(f"{ANNUAIRE}?{params}", headers=UA), timeout=8) as r:
        brut = r.read(MAX_ANNUAIRE + 1)  # G6 : hôte constant, lecture bornée
    if len(brut) > MAX_ANNUAIRE:
        raise Refus("réponse de l'annuaire trop longue")
    stations = json.loads(brut)
    return [
        {"nom": s["name"].strip(), "url": s["url_resolved"], "codec": s["codec"],
         "debit": s["bitrate"], "pays": s["countrycode"]}
        for s in stations
        if not s.get("hls") and not s["url_resolved"].split("?")[0].lower().endswith(".m3u8")
    ][:20]


def client_autorise(ip):
    a = ipaddress.ip_address(ip.split("%")[0])
    return any(a in r for r in CLIENTS_AUTORISES)


def volume():
    return int(champ(soap("RenderingControl", "GetVolume", Channel="Master"), "CurrentVolume"))


def regler_volume(n):
    n = max(0, min(100, n))
    soap("RenderingControl", "SetVolume", Channel="Master", DesiredVolume=n)
    return n


def etat():
    info = soap("AVTransport", "GetTransportInfo")
    uri = champ(soap("AVTransport", "GetMediaInfo"), "CurrentURI") or ""
    uri = uri.replace("&amp;", "&")
    return {"etat": champ(info, "CurrentTransportState"), "volume": volume(), "uri": uri,
            "titre": (DERNIER.get(base(uri)) or nom_de(uri)) if uri else None}


PAGE = """<!doctype html><html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="apple-mobile-web-app-capable" content="yes"><title>Enceinte</title>
<style>body{font:17px system-ui;margin:0;padding:1.2em;background:#111;color:#eee;max-width:460px}
.g{display:grid;grid-template-columns:1fr 1fr;gap:.5em}
button,input{font:inherit;padding:.9em;border:0;border-radius:.5em;background:#2a2a2a;color:#eee}
button:active{background:#555}input{width:100%;box-sizing:border-box;margin:.6em 0 .3em}
#e{margin:.8em 0;opacity:.8}.l div{display:flex;gap:.4em;align-items:center;margin:.3em 0}
.l span{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.l small{opacity:.5}.l button{padding:.5em .8em}</style></head><body>
<div id="e">…</div>
<div class="g" id="f"></div>
<button id="ed" onclick="edit=!edit;favs()" style="margin-top:.5em;padding:.4em .8em">✎ favoris</button>
<div class="g" style="margin-top:.5em"><button onclick="go('vol/down')">Vol −</button>
<button onclick="go('vol/up')">Vol +</button>
<button onclick="go('stop')" style="grid-column:span 2">Stop</button></div>
<input id="q" placeholder="Chercher une radio…" enterkeyhint="search">
<input id="u" placeholder="…ou coller l'URL d'un flux" enterkeyhint="go">
<div class="l" id="r"></div>
<script>
const $=id=>document.getElementById(id),enc=encodeURIComponent;
function el(t,txt,fn){const x=document.createElement(t);x.textContent=txt;if(fn)x.onclick=fn;return x}
let garde=0; // une erreur reste lisible 6 s malgré le rafraîchissement
async function j(p){try{const r=await fetch(p);const d=await r.json();if(!r.ok)alertE(d.erreur);return d}
catch(x){alertE('relais injoignable');return{}}}
function alertE(m){garde=Date.now()+6000;$('e').textContent='⚠ '+m}
async function maj(){let t;try{const r=await fetch('status'),s=await r.json();
t=r.ok?(s.titre||'—')+' · '+s.etat+' · vol '+s.volume:'⚠ enceinte injoignable ('+s.erreur+')'}catch(x){t='⚠ relais injoignable'}
if(Date.now()>=garde)$('e').textContent=t}
async function go(p){garde=0;await j(p);setTimeout(maj,500)}
let edit=false;
async function favs(){const f=await j('radios');if(!Array.isArray(f))return;$('ed').textContent=edit?'✓ terminé':'✎ favoris';
$('f').replaceChildren(...f.map((x,i)=>{if(!edit)return el('button',x.nom,()=>go('r/'+(i+1)));
const d=el('div');d.style.cssText='display:flex;gap:.3em;grid-column:span 2';const s=el('span',x.nom);s.style.cssText='flex:1;align-self:center';
d.append(s,el('button','↑',async()=>{await j('up/'+(i+1));favs()}),el('button','✕',async()=>{await j('unfav/'+(i+1));favs()}));return d}))}
function play(x){go('play?url='+enc(x.url)+'&nom='+enc(x.nom))}
$('q').onkeydown=async e=>{if(e.key!=='Enter')return;const r=await j('search?q='+enc($('q').value));if(!Array.isArray(r))return;
$('r').replaceChildren(...r.map(x=>{const d=el('div');const s=el('span',x.nom+' ');
s.append(el('small',[x.pays,x.codec,x.debit&&x.debit+'k'].filter(Boolean).join(' ')));
d.append(s,el('button','▶',()=>play(x)),el('button','★',async()=>{await j('fav?nom='+enc(x.nom)+'&url='+enc(x.url));favs()}));return d}))}
$('u').onkeydown=e=>{if(e.key==='Enter')play({url:$('u').value,nom:''})}
favs();maj();setInterval(maj,5000)
</script></body></html>"""


class Relais(BaseHTTPRequestHandler):
    def repondre(self, code, corps, type_="application/json"):
        b = corps.encode()
        self.send_response(code)
        self.send_header("Content-Type", f"{type_}; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if not client_autorise(self.client_address[0]):
            return self.repondre(403, json.dumps({"erreur": "LAN uniquement"}))
        if HOTES and (self.headers.get("Host") or "").lower() not in HOTES:
            return self.repondre(421, json.dumps({"erreur": "hôte inconnu"}))
        u = urllib.parse.urlsplit(self.path)
        p = u.path.strip("/")
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        try:
            if p == "":
                return self.repondre(200, PAGE, "text/html")
            if p == "play":
                res = jouer(q.get("url", ""), q.get("nom"))
            elif re.fullmatch(r"r/\d+", p):
                f = favori(int(p[2:]))
                res = jouer(f["url"], f["nom"])
            elif p == "radios":
                res = favoris()
            elif p == "fav":
                res = ajouter(q.get("nom", ""), q.get("url", ""))
            elif re.fullmatch(r"unfav/\d+", p):
                res = retirer(int(p[6:]))
            elif re.fullmatch(r"up/\d+", p):
                res = monter(int(p[3:]))
            elif p == "search":
                res = chercher(q.get("q", ""))
            elif p == "stop":
                soap("AVTransport", "Stop")
                res = {"ok": True}
            elif p in ("vol/up", "vol/down"):
                res = {"ok": True, "volume": regler_volume(volume() + (PAS_VOLUME if p.endswith("up") else -PAS_VOLUME))}
            elif re.fullmatch(r"vol/\d{1,3}", p):
                res = {"ok": True, "volume": regler_volume(int(p[4:]))}
            elif p == "status":
                res = etat()
            else:
                return self.repondre(404, json.dumps({"erreur": "route inconnue"}))
            self.repondre(200, json.dumps(res, ensure_ascii=False))
        except Refus as e:
            self.repondre(400, json.dumps({"erreur": str(e)}, ensure_ascii=False))
        except Exception as e:  # enceinte ou annuaire injoignable, SOAP fault…
            self.repondre(502, json.dumps({"erreur": str(e)}, ensure_ascii=False))

    def log_message(self, fmt, *args):
        print(f"{self.address_string()} {fmt % args}", flush=True)


if __name__ == "__main__":
    if not ENCEINTE:
        sys.exit("url2speaker : ENCEINTE_IP manquante, ex. ENCEINTE_IP=192.168.1.50 python3 url2speaker.py")
    print(f"url2speaker {VERSION} : http://{ECOUTE[0]}:{ECOUTE[1]}/ -> {ENCEINTE}", flush=True)
    ThreadingHTTPServer(ECOUTE, Relais).serve_forever()
