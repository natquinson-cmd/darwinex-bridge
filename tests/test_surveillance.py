# -*- coding: utf-8 -*-
"""Tests du démarrage patient et de la surveillance. Aucun réseau, aucun ordre, aucun config.json.
   python tests/test_surveillance.py"""
import json, os, subprocess, sys, tempfile, time, unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import bridge_ig_mt5 as b

CFG = {"dry_run": True, "ig": {}, "mt5": {"login": 1}, "telegram": {}}


class Horloge:
    """Horloge simulée : sleep() avance le temps sans attendre."""
    def __init__(self): self.t = 1_800_000_000.0
    def time(self): return self.t
    def sleep(self, s): self.t += s


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.h = Horloge()
        self.tg, self.fb = [], []
        self.reseau_tg = True
        def tg(cfg, msg, parse_mode=None):
            if self.reseau_tg: self.tg.append(msg)
            return self.reseau_tg
        for cible, val in [("ALIVE_FILE", self.dir / "alive"), ("WATCH_FILE", self.dir / "w.json"),
                           ("PAUSE_FILE", self.dir / "pause"), ("tg_alert", tg),
                           ("fb_write", lambda c, p, d, timeout=8: self.fb.append(d) or True),
                           ("mt5", None), ("_last_alive", 0.0), ("_last_hb", 0.0), ("_instance_lock", object())]:
            p = mock.patch.object(b, cible, val); p.start(); self.addCleanup(p.stop)
        for n in ("time", "sleep"):
            p = mock.patch.object(b.time, n, getattr(self.h, n)); p.start(); self.addCleanup(p.stop)
        b.log.disabled = True


class FauxIG:
    def __init__(self, echecs, refus=False):
        self.echecs, self.refus, self.logins, self._auth_pause = echecs, refus, 0, 0.0
    def login(self):
        self.logins += 1
        if self.logins <= self.echecs:
            if self.refus: self._auth_pause = b.time.time() + 900
            raise RuntimeError("IG refuse les identifiants" if self.refus else "getaddrinfo failed")
        self._auth_pause = 0.0
    def equity(self): return 19000.0
    def positions(self): return {}


class Demarrage(Base):
    def test_reseau_ok_du_premier_coup(self):
        self.assertEqual(b.ig_connect_retry(CFG, FauxIG(0), {"map": {}}), 0)
        self.assertEqual(self.tg, [])

    def test_panne_reseau_du_30_12(self):
        ig, t0 = FauxIG(25), self.h.t
        self.assertGreater(b.ig_connect_retry(CFG, ig, {"map": {}}), 0)
        self.assertEqual(ig.logins, 26)
        self.assertGreater(self.h.t - t0, 12 * 60)
        self.assertEqual(len(self.tg), 1)                 # une seule alerte
        self.assertTrue(any(d["ok"] is False for d in self.fb))

    def test_alerte_repartie_quand_telegram_revient(self):
        self.reseau_tg = False
        ig = FauxIG(8)
        vrai = ig.login
        def login():
            if ig.logins == 6: self.reseau_tg = True
            vrai()
        ig.login = login
        b.ig_connect_retry(CFG, ig, {"map": {}})
        self.assertEqual(len(self.tg), 1)

    def test_identifiants_refuses_menage_ig(self):
        ig, t0 = FauxIG(4, refus=True), self.h.t
        b.ig_connect_retry(CFG, ig, {"map": {}})
        self.assertGreater(self.h.t - t0, 2 * 900 + 2 * 4 * 3600)   # 15 min, 15 min, puis 4 h
        self.assertEqual(len(self.tg), 1)

    def test_signe_de_vie_regulier_pendant_l_attente(self):
        ecarts, dernier = [], [self.h.t]
        vrai = b.signe_de_vie
        def espion():
            ecarts.append(self.h.t - dernier[0]); dernier[0] = self.h.t; vrai()
        with mock.patch.object(b, "signe_de_vie", espion):
            b.ig_connect_retry(CFG, FauxIG(4, refus=True), {"map": {}})
        self.assertLess(max(ecarts), 120)                 # jamais pris pour un pont figé


class Surveillance(Base):
    def setUp(self):
        super().setUp()
        self.verrou, self.cmds, self.run_code, self.repart = False, [], 0, True
        def sch(*a):
            self.cmds.append(a[0])
            if a[0] == "/End": self.verrou = False
            if a[0] == "/Run" and self.run_code == 0 and self.repart:
                self.verrou = True; self.vie(0)
            return self.run_code if a[0] == "/Run" else 0
        for n, f in [("verrou_tenu", lambda: self.verrou), ("_schtasks", sch),
                     ("_tuer_pont", lambda: self.cmds.append("kill"))]:
            p = mock.patch.object(b, n, f); p.start(); self.addCleanup(p.stop)

    def vie(self, age):
        b.ALIVE_FILE.write_text("123"); os.utime(b.ALIVE_FILE, (self.h.t - age,) * 2)

    def test_pont_sain(self):
        self.verrou = True; self.vie(5); b.surveiller(CFG)
        self.assertEqual((self.cmds, self.tg), ([], []))

    def test_pont_mort_relance(self):
        self.vie(300); b.surveiller(CFG)
        self.assertEqual(self.cmds, ["/Run"]); self.assertEqual(len(self.tg), 1)

    def test_vient_de_s_arreter_on_attend(self):          # update.bat entre /End et /Run
        self.vie(20); b.surveiller(CFG); self.assertEqual(self.cmds, [])

    def test_pont_fige_arrete_puis_relance(self):
        self.verrou = True; self.vie(3600); b.surveiller(CFG)
        self.assertEqual(self.cmds, ["/End", "/Run"])

    def test_vps_sorti_de_veille_pas_fige(self):
        self.verrou = True; self.vie(3600)
        def sleep(s): self.h.t += s; self.vie(1)
        with mock.patch.object(b.time, "sleep", sleep): b.surveiller(CFG)
        self.assertEqual(self.cmds, [])

    def test_ancienne_version_sans_signe_de_vie(self):
        self.verrou = True; b.surveiller(CFG); self.assertEqual(self.cmds, [])

    def test_pause_volontaire(self):
        b.PAUSE_FILE.write_text(""); self.vie(9999); b.surveiller(CFG)
        self.assertEqual((self.cmds, self.tg), ([], []))

    def test_relances_espacees_et_alertes_limitees(self):
        self.repart = False; self.vie(300)
        for _ in range(12 * 30):                          # 12 h, un passage toutes les 2 min
            b.surveiller(CFG); self.h.t += 120
        self.assertLessEqual(len(self.cmds), 18); self.assertEqual(len(self.tg), 2)

    def test_compteur_remis_a_zero(self):
        self.vie(300); b.surveiller(CFG)
        self.h.t += 1000; self.vie(1); b.surveiller(CFG)
        self.assertEqual(json.loads(b.WATCH_FILE.read_text(encoding="utf-8"))["relances"], 0)

    def test_alerte_en_attente_envoyee_plus_tard(self):
        self.reseau_tg = False; self.vie(300); b.surveiller(CFG); self.assertEqual(self.tg, [])
        self.reseau_tg = True; self.h.t += 120; self.vie(1); b.surveiller(CFG); b.surveiller(CFG)
        self.assertEqual(len(self.tg), 1)

    def test_tache_absente(self):
        self.run_code = 1; self.vie(300); b.surveiller(CFG)
        self.assertIn("start_pont.bat", self.tg[0])


class DemarrageComplet(Base):
    """main() de bout en bout, tout est simulé : le réseau revient au 4e essai."""
    def test_main(self):
        cfg = dict(CFG, mapping={"NASDAQ": {"mt5_symbol": "NDX"}}, schedule={"eod_sync": "22:05"}, poll_seconds=2)
        ig, cycles = FauxIG(3), []
        b.PAUSE_FILE.write_text("")
        def cycle(*a):
            cycles.append(1)
            if len(cycles) == 5: raise KeyboardInterrupt
        faux = mock.MagicMock(); faux.account_info.return_value = mock.Mock(currency="USD", equity=1.0)
        with mock.patch.multiple(b, mt5=faux, load_config=lambda: cfg, load_state=lambda: {"map": {}},
                                 acquire_single_instance=lambda: True, IGClient=lambda c: ig,
                                 mt5_connect_retry=lambda c, s: None, euro_per_point_per_lot=lambda s: 1.0,
                                 reconcile_at_startup=lambda *a: None, sync_cycle=cycle, eod_failsafe=lambda *a: None), \
             mock.patch.object(sys, "argv", ["bridge_ig_mt5.py"]):
            b.main()
        self.assertEqual(len(cycles), 5)
        self.assertFalse(b.PAUSE_FILE.exists())
        self.assertTrue(b.ALIVE_FILE.exists())
        self.assertIn("min d'attente d'IG", self.tg[-1])


@unittest.skipUnless(sys.platform == "win32", "Windows")
class VraiVerrou(unittest.TestCase):
    def test_mutex_vu_depuis_un_autre_processus(self):
        nom = "TestPontVerrou_" + str(os.getpid())
        with mock.patch.object(b, "MUTEX_NAME", nom):
            self.assertFalse(b.verrou_tenu())
            p = subprocess.Popen([sys.executable, "-c",
                "import ctypes,sys;h=ctypes.windll.kernel32.CreateMutexW(None,False,%r);print('ok',flush=True);sys.stdin.read()" % nom],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            p.stdout.readline()
            self.assertTrue(b.verrou_tenu())
            p.communicate(b"")
            self.assertFalse(b.verrou_tenu())


if __name__ == "__main__":
    unittest.main(verbosity=2)
