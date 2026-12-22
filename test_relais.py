"""Tests du relais de bout en bout, face à un faux renderer UPnP local. Stdlib : python3 -I test_relais.py -v"""
import html
import importlib.util
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ICI = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(ICI, "url2speaker.py")
spec = importlib.util.spec_from_file_location("url2speaker", SCRIPT)
E = importlib.util.module_from_spec(spec)
spec.loader.exec_module(E)

FLUX = "http://flux.example/a?x=1&y=2"


class Renderer(BaseHTTPRequestHandler):
    """Garde l'URL, l'état et le volume, comme une enceinte."""
    etat = {}
    actions = []

    def do_POST(self):
        corps = self.rfile.read(int(self.headers["Content-Length"])).decode()
        action = self.headers["SOAPACTION"].strip('"').split("#")[1]
        self.actions.append((self.path, action))
        val = lambda nom: re.search(f"<{nom}>(.*?)</{nom}>", corps, re.S).group(1)
        rep = ""
        if action == "SetAVTransportURI":
            self.etat["uri"] = val("CurrentURI")  # reste échappée, comme en XML
            self.etat["didl"] = html.unescape(val("CurrentURIMetaData"))
        elif action == "Play":
            self.etat["transport"] = "PLAYING"
        elif action == "Stop":
            self.etat["transport"] = "STOPPED"
        elif action == "SetVolume":
            self.etat["volume"] = int(val("DesiredVolume"))
        elif action == "GetVolume":
            rep = f"<CurrentVolume>{self.etat['volume']}</CurrentVolume>"
        elif action == "GetTransportInfo":
            rep = f"<CurrentTransportState>{self.etat['transport']}</CurrentTransportState>"
        elif action == "GetMediaInfo":
            rep = f"<CurrentURI>{self.etat['uri']}</CurrentURI>"
        b = f"<r>{rep}</r>".encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def log_message(self, *a):
        pass


def port_ferme():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class RelaisSilencieux(E.Relais):
    def log_message(self, *a):
        pass


class BoutEnBout(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rend = ThreadingHTTPServer(("127.0.0.1", 0), Renderer)
        cls.rel = ThreadingHTTPServer(("127.0.0.1", 0), RelaisSilencieux)
        for s in (cls.rend, cls.rel):
            threading.Thread(target=s.serve_forever, daemon=True).start()
        cls.port_rend = cls.rend.server_address[1]

    @classmethod
    def tearDownClass(cls):
        for s in (cls.rend, cls.rel):
            s.shutdown()
            s.server_close()

    def setUp(self):
        Renderer.etat.clear()
        Renderer.etat.update(uri="", transport="STOPPED", volume=20)
        Renderer.actions.clear()
        E.DERNIER.clear()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for nom, val in {"ENCEINTE": "127.0.0.1", "PORTS_UPNP": (self.port_rend,), "HOTES": set(),
                         "RADIOS": os.path.join(tmp.name, "radios.txt")}.items():
            self.addCleanup(setattr, E, nom, getattr(E, nom))
            setattr(E, nom, val)

    def get(self, chemin):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.rel.server_address[1]}{chemin}", timeout=5) as r:
                code, corps = r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            code, corps = e.code, e.read().decode()
            e.close()
        return code, corps if chemin == "/" else json.loads(corps)

    def test_page(self):
        code, corps = self.get("/")
        self.assertEqual(code, 200)
        self.assertIn("<!doctype html>", corps)

    def test_jouer_puis_etat_puis_stop(self):
        code, r = self.get("/play?" + urllib.parse.urlencode({"url": FLUX, "nom": "A & <B>"}))
        self.assertEqual((code, r["url"]), (200, FLUX))
        self.assertEqual(html.unescape(Renderer.etat["uri"]), FLUX)
        self.assertIn("<dc:title>A &amp; &lt;B&gt;</dc:title>", Renderer.etat["didl"])
        _, s = self.get("/status")
        self.assertEqual(s, {"etat": "PLAYING", "volume": 20, "uri": FLUX, "titre": "A & <B>"})
        self.assertEqual(self.get("/stop")[0], 200)
        self.assertEqual(Renderer.etat["transport"], "STOPPED")

    def test_volume_borne(self):
        self.assertEqual(self.get("/vol/up")[1]["volume"], 25)
        self.assertEqual(self.get("/vol/down")[1]["volume"], 20)
        self.assertEqual(self.get("/vol/999")[1]["volume"], 100)
        self.assertEqual(Renderer.etat["volume"], 100)

    def test_favoris(self):
        for n in "ab":
            self.get(f"/fav?nom={n}&url=http://flux.example/{n}")
        self.get("/up/2")
        self.assertEqual([f["nom"] for f in self.get("/radios")[1]], ["b", "a"])
        self.assertEqual(self.get("/r/1")[1]["titre"], "b")
        self.get("/unfav/1")
        self.assertEqual([f["nom"] for f in self.get("/radios")[1]], ["a"])
        self.assertEqual(self.get("/r/9")[0], 400)

    def ecrire(self, texte):
        with open(E.RADIOS, "w", encoding="utf-8") as f:
            f.write(texte)

    def noms(self):
        return [f["nom"] for f in self.get("/radios")[1]]

    def test_favori_nom_en_diese(self):
        self.get("/fav?" + urllib.parse.urlencode({"nom": "# TOP 100", "url": FLUX}))
        self.get("/fav?" + urllib.parse.urlencode({"nom": "##", "url": "http://flux.example/b"}))
        self.assertEqual(self.noms(), ["TOP 100", "http://flux.example/b"])

    def test_favoris_sans_saut_de_ligne_final(self):
        self.ecrire("A\thttp://flux.example/a")
        self.get("/fav?nom=B&url=http://flux.example/b")
        self.assertEqual(self.noms(), ["A", "B"])
        self.ecrire("A\thttp://flux.example/a\nB\thttp://flux.example/b")
        self.get("/up/2")
        self.assertEqual(self.noms(), ["B", "A"])

    def test_favori_url_avec_saut_de_ligne(self):
        self.assertEqual(self.get("/fav?nom=A&url=http://flux.example/a%0AX%09http://flux.example/x")[0], 400)
        self.assertEqual(self.noms(), [])

    def test_favoris_distingues_par_la_query(self):
        for n in "12":
            self.get("/fav?" + urllib.parse.urlencode({"nom": n, "url": f"http://flux.example/s?id={n}"}))
        self.assertEqual(self.noms(), ["1", "2"])
        self.get("/r/2")
        E.DERNIER.clear()
        self.assertEqual(self.get("/status")[1]["titre"], "2")

    def test_favoris_fichier_absent(self):
        for chemin in ("/unfav/1", "/up/1"):
            self.assertEqual(self.get(chemin), (400, {"erreur": "favori inconnu"}))

    def test_recherche_ecarte_le_hls(self):
        def station(nom, url, hls=0):
            return {"name": nom, "url_resolved": url, "codec": "MP3", "bitrate": 128, "countrycode": "FR", "hls": hls}
        stations = [station(" ok ", "http://flux.example/a?x=1"), station("hls", "http://flux.example/b", 1),
                    station("m3u8", "http://flux.example/c.m3u8"), station("query", "http://flux.example/d.M3U8?t=1")]

        class Annuaire(BaseHTTPRequestHandler):
            def do_GET(self):
                b = json.dumps(stations).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def log_message(self, *a):
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Annuaire)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.addCleanup(setattr, E, "ANNUAIRE", E.ANNUAIRE)
        E.ANNUAIRE = f"http://127.0.0.1:{srv.server_address[1]}/"
        self.assertEqual([s["nom"] for s in self.get("/search?q=x")[1]], ["ok"])

    def test_hls_refuse(self):
        self.assertEqual(self.get("/play?url=http://flux.example/x.m3u8")[0], 400)
        self.assertEqual(Renderer.actions, [])

    def test_repli_de_port(self):
        E.PORTS_UPNP = (port_ferme(), self.port_rend)
        self.assertEqual(self.get("/vol/30"), (200, {"ok": True, "volume": 30}))

    def test_enceinte_injoignable(self):
        E.PORTS_UPNP = (port_ferme(),)
        self.assertEqual(self.get("/status")[0], 502)

    def test_client_hors_reseau_refuse(self):
        self.addCleanup(setattr, E, "CLIENTS_AUTORISES", E.CLIENTS_AUTORISES)
        E.CLIENTS_AUTORISES = E._reseaux("192.168.1.0/24")
        self.assertEqual(self.get("/vol/30")[0], 403)
        self.assertEqual(Renderer.actions, [])

    def test_hote_connu_accepte(self):
        E.HOTES = {f"127.0.0.1:{self.rel.server_address[1]}"}
        self.assertEqual(self.get("/vol/30")[0], 200)

    def test_hote_inconnu_refuse(self):
        E.HOTES = {"autre.example"}
        self.assertEqual(self.get("/vol/30")[0], 421)
        self.assertEqual(Renderer.actions, [])


class Reglages(unittest.TestCase):
    def lancer(self, **env):
        propre = {k: v for k, v in os.environ.items() if not k.startswith("ENCEINTE_")}
        return subprocess.run([sys.executable, "-I", SCRIPT], env={**propre, **env},
                              capture_output=True, text=True, encoding="utf-8", timeout=10)

    def test_reseaux_par_defaut(self):
        for ip in ("192.168.1.2", "10.1.2.3", "172.20.0.1", "127.0.0.1"):
            self.assertTrue(E.client_autorise(ip), ip)
        for ip in ("100.64.0.1", "8.8.8.8", "172.32.0.1", "::1"):
            self.assertFalse(E.client_autorise(ip), ip)

    def test_ip_absente(self):
        r = self.lancer()
        self.assertEqual(r.returncode, 1)
        self.assertIn("ENCEINTE_IP", r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    def test_cidr_invalide(self):
        r = self.lancer(ENCEINTE_IP="127.0.0.1", ENCEINTE_CLIENTS="nimporte")
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("Traceback", r.stderr)


if __name__ == "__main__":
    unittest.main()
