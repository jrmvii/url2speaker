"""Tests des garde-fous G1–G6. Stdlib : python3 -m unittest -v test_garde_fous

Un serveur local joue « Internet » : le nom public.test est validé comme 8.8.8.8 (globale),
puis la connexion épinglée est redirigée vers 127.0.0.1. Toute autre cible passe par la
validation réelle, donc 127.0.0.1, le LAN, etc. doivent être refusés AVANT tout connect.
"""
import importlib.util
import os
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ICI = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("url2speaker", os.path.join(ICI, "url2speaker.py"))
E = importlib.util.module_from_spec(spec)
spec.loader.exec_module(E)

VUS = []  # chemins reçus par le serveur local


class Faux(BaseHTTPRequestHandler):
    def do_GET(self):
        VUS.append(self.path)
        port = self.server.server_address[1]
        routes = {
            "/ok.m3u": (200, "#EXTM3U\nhttp://flux.example/stream\n"),
            "/ok.pls": (200, "[playlist]\nFile1=https://flux.example/a.mp3\n"),
            "/vers-loopback.m3u": (302, f"http://127.0.0.1:{port}/cache.m3u"),
            "/vers-ftp.m3u": (302, "ftp://public.test/x.m3u"),
            "/boucle": (302, "/boucle"),
            "/contient-loopback.m3u": (200, f"http://127.0.0.1:{port}/cache.m3u\n"),
            "/p1.m3u": (200, f"http://public.test:{port}/p2.m3u\n"),
            "/p2.m3u": (200, f"http://public.test:{port}/p3.m3u\n"),
            "/p3.m3u": (200, "http://flux.example/fond\n"),
            "/n1.m3u": (200, f"http://public.test:{port}/p3.m3u\n"),
            "/gros.m3u": (200, "#" * (200 * 1024) + "\nhttp://flux.example/apres\n"),
            "/404.m3u": (404, "non"),
        }
        if self.path == "/lent.m3u":  # en-têtes puis un octet toutes les 0,2 s
            self.send_response(200)
            self.send_header("Content-Length", "1000")
            self.end_headers()
            try:
                for _ in range(1000):
                    self.wfile.write(b"#")
                    self.wfile.flush()
                    time.sleep(0.2)
            except OSError:
                pass
            return
        code, corps = routes.get(self.path, (404, "non"))
        self.send_response(code)
        if code == 302:
            self.send_header("Location", corps)
            corps = ""
        b = corps.encode()
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def log_message(self, *a):
        pass


class GardeFous(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), Faux)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls._adresses, cls._cible = E._adresses, E._cible
        faux_dns = {"public.test": ["8.8.8.8"], "melange.test": ["8.8.8.8", "192.168.1.30"],
                    "loop.test": ["127.0.0.1"], "mappe.test": ["::ffff:127.0.0.1"]}
        E._adresses = lambda h, p: faux_dns[h] if h in faux_dns else cls._adresses(h, p)
        E._cible = lambda ip: "127.0.0.1" if ip == "8.8.8.8" else ip

    @classmethod
    def tearDownClass(cls):
        E._adresses, E._cible = cls._adresses, cls._cible
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        VUS.clear()

    def u(self, chemin, hote="public.test"):
        return f"http://{hote}:{self.port}{chemin}"

    def refuse(self, url):
        with self.assertRaises(E.Refus) as c:
            E.resoudre(url)
        self.assertEqual(str(c.exception), E.REFUS_PLAYLIST)

    # --- cas nominaux
    def test_m3u_publique(self):
        self.assertEqual(E.resoudre(self.u("/ok.m3u")), "http://flux.example/stream")

    def test_pls_publique(self):
        self.assertEqual(E.resoudre(self.u("/ok.pls")), "https://flux.example/a.mp3")

    def test_flux_direct_non_telecharge(self):
        self.assertEqual(E.resoudre("http://192.168.1.20:4533/rest/stream?id=1"),
                         "http://192.168.1.20:4533/rest/stream?id=1")  # G5 : schéma seul
        self.assertEqual(VUS, [])

    def test_profondeur_2_admise(self):
        self.assertEqual(E.resoudre(self.u("/n1.m3u")), "http://flux.example/fond")

    # --- G2 : cibles non globales, refusées avant tout connect
    def test_loopback_direct(self):
        self.refuse(f"http://127.0.0.1:{self.port}/ok.m3u")
        self.assertEqual(VUS, [])

    def test_lan_direct(self):
        self.refuse("http://192.168.1.30/a.m3u")

    def test_nom_vers_loopback(self):  # façon 127.0.0.1.nip.io
        self.refuse(self.u("/ok.m3u", "loop.test"))
        self.assertEqual(VUS, [])

    def test_ipv4_mappee(self):
        self.refuse(self.u("/ok.m3u", "mappe.test"))

    def test_resolution_melangee(self):
        self.refuse(self.u("/ok.m3u", "melange.test"))
        self.assertEqual(VUS, [])

    def test_redirection_vers_loopback(self):
        self.refuse(self.u("/vers-loopback.m3u"))
        self.assertEqual(VUS, ["/vers-loopback.m3u"])  # /cache.m3u jamais demandé

    def test_m3u_qui_pointe_le_loopback(self):
        # le flux final n'est vérifié qu'en schéma (G5), mais une playlist imbriquée est téléchargée : refus
        self.refuse(self.u("/contient-loopback.m3u"))
        self.assertNotIn("/cache.m3u", VUS)

    # --- G1, G4
    def test_redirection_ftp(self):
        self.refuse(self.u("/vers-ftp.m3u"))

    def test_trop_de_redirections(self):
        with self.assertRaises(E.Bloque):
            E.telecharger(self.u("/boucle"), time.monotonic() + 5)
        self.assertEqual(len(VUS), E.MAX_REDIRECTIONS + 1)

    def test_profondeur_3_refusee(self):
        self.refuse(self.u("/p1.m3u"))
        self.assertNotIn("/p3.m3u", VUS)

    def test_lecture_bornee(self):
        corps = E.telecharger(self.u("/gros.m3u"), time.monotonic() + 5)
        self.assertEqual(len(corps), E.MAX_PLAYLIST)

    def test_budget_epuise(self):
        with self.assertRaises(E.Bloque):
            E.telecharger(self.u("/ok.m3u"), time.monotonic() - 1)

    def test_echeance_dure_serveur_lent(self):
        t0 = time.monotonic()
        with self.assertRaises(E.Bloque):
            E.telecharger(self.u("/lent.m3u"), t0 + 1)
        self.assertLess(time.monotonic() - t0, 2)

    # --- G3 : même message pour injoignable et refusé
    def test_injoignable_meme_message(self):
        self.refuse(self.u("/404.m3u"))
        self.refuse("http://public.test:1/ferme.m3u")


if __name__ == "__main__":
    unittest.main()
