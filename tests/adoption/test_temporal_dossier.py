"""Consistency checks of the Temporal provider dossier (EXEC-TEMPORAL-PINS-001).

Standard library only. Reads the three dossier files by this file's own path, writes nothing and opens no socket.
The negative cases change in-memory copies only.
"""

import copy
import datetime
import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DOSSIER = ROOT / "adoption" / "temporal"
HEX64 = re.compile(r"[0-9a-f]{64}")
PLACEHOLDERS = ("<server version>", "<sdk version>", "<pin date>", "UNRESOLVED", "pending:")
ENTRY_KEYS = ("fileName", "version", "sha256", "size", "licence", "uploadTime", "mirrorObject")
# The reviewed closure: the digests the part-2 report computed and the mirror holds (manifest CLOSURE_MANIFEST).
PINNED = frozenset({
    "335d37c48a9421d0b5580633bb8ca9028688a0c98f91330db7126ba672fa6366",
    "481caa481374e813c1b176ada14e97f1f67a4539ce9cfeb3f350d78d6370c2e8",
    "5155e48569e0dabff303fdf578db96cd31ea9a4a63b18018a4ceac6b0ae17462",
    "5d6e856972be812573948df02da2257344c407a8eaa99977b5d38be54448305a",
    "6260f110b6853d2d7f8daa31793d1fac44096077e3b058dc3482de6ac50bc543",
    "89f23aa53c24553a2416fd4fd1ec06f74fa42b14b546d8883128813f775bbfd2",
    "ed457244ed5185a3e4a2ecccd40bff1d11583380b9b80ecf314589463540f3f8",
})
CLOSURE_MANIFEST = "3bbc33568812e53818ee065bf58fac2e206d5df420333c3890b863371851d904"


def _time(text):
    return datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))


def _digest(case, value):
    case.assertIsInstance(value, str)
    case.assertIsNotNone(HEX64.fullmatch(value), value)


def _check_entries(case, closure):
    case.assertTrue(closure)
    for e in closure:
        for key in ENTRY_KEYS:
            case.assertIn(key, e, e.get("fileName"))
        _digest(case, e["sha256"])
        case.assertIsInstance(e["size"], int)
        case.assertGreater(e["size"], 0)
        case.assertTrue(e["licence"]["expression"])
        case.assertEqual(e["mirrorObject"], "sha256/" + e["sha256"])
        _time(e["uploadTime"])
    case.assertEqual(len({e["sha256"] for e in closure}), len(closure))


def _check_inventory(case, provider):
    closure = provider["closure"]
    case.assertEqual({e["sha256"] for e in closure}, PINNED)
    manifests = [m for m in provider["mirror"]["manifests"] if m["sha256"] == CLOSURE_MANIFEST]
    case.assertEqual(len(manifests), 1)
    case.assertEqual(manifests[0]["entries"], len(closure))
    server = provider["server"]["version"]
    required = (
        ("release-asset", "fileName", "temporal_%s_linux_amd64.tar.gz" % server),
        ("release-asset", "fileName", "checksums.txt"),
        ("wheel", "purl", "pkg:pypi/temporalio@%s" % provider["sdk"]["version"]),
    )
    for kind, key, value in required:
        found = [e for e in closure if e.get("kind") == kind and e.get(key) == value]
        case.assertEqual(len(found), 1, value)


def _check_sbom(case, closure, sbom):
    case.assertEqual(sbom["bomFormat"], "CycloneDX")
    comps = sbom["components"]
    for c in comps:
        _digest(case, c["hashes"][0]["content"])
    by_hash = {c["hashes"][0]["content"]: c for c in comps}
    case.assertEqual(len(by_hash), len(comps))
    case.assertEqual(set(by_hash), {e["sha256"] for e in closure})
    for e in closure:
        c = by_hash[e["sha256"]]
        case.assertEqual(c["hashes"], [{"alg": "SHA-256", "content": e["sha256"]}])
        case.assertEqual(c["name"], e["fileName"])
        case.assertEqual(c["version"], e["version"])
        case.assertEqual(c["licenses"], [{"expression": e["licence"]["expression"]}])


def _check_quarantine(case, provider):
    q = provider["quarantine"]
    case.assertEqual(sorted(q), ["decisionRef", "exemption", "minimumDays", "policyItem", "source"])
    case.assertIn(q["source"], ("OWNER_DECISION", "POLICY_IN_FORCE"))
    case.assertIs(type(q["minimumDays"]), int)
    case.assertGreaterEqual(q["minimumDays"], 7)
    case.assertEqual(q["policyItem"], "SUPPLY-QUARANTINE-001")
    exemption = q["exemption"]
    case.assertEqual(exemption["kind"], "SECURITY_UPDATE")
    case.assertIs(type(exemption["used"]), bool)
    if exemption["used"]:
        reason = exemption.get("reason")
        case.assertIsInstance(reason, str)
        case.assertTrue(reason.strip())
        return
    pinned = _time(provider["pinnedAt"])
    for e in provider["closure"]:
        case.assertLessEqual(_time(e["uploadTime"]) + datetime.timedelta(days=q["minimumDays"]), pinned,
                             e["fileName"])


class TemporalDossierTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.provider = json.loads((DOSSIER / "PROVIDER.json").read_text(encoding="utf-8"))
        cls.sbom = json.loads((DOSSIER / "SBOM.cdx.json").read_text(encoding="utf-8"))
        cls.closure = cls.provider["closure"]

    def test_identity_and_state(self):
        p = self.provider
        self.assertEqual(p["moduleId"], "planeon.orchestrator.temporal")
        self.assertEqual(p["role"], "OPTIONAL")
        self.assertIs(p["selectable"], False)
        self.assertEqual(p["evidenceState"], "PACKET_PUBLISHED")
        self.assertNotIn("READY", json.dumps(p))

    def test_closure_entries(self):
        _check_entries(self, self.closure)

    def test_inventory(self):
        _check_inventory(self, self.provider)

    def test_no_sdist(self):
        for e in self.closure:
            self.assertIn(e.get("kind"), ("wheel", "release-asset"), e["fileName"])
            if e["kind"] == "wheel":
                self.assertTrue(e["fileName"].endswith(".whl"))

    def test_sbom_matches_record(self):
        _check_sbom(self, self.closure, self.sbom)

    def test_quarantine(self):
        _check_quarantine(self, self.provider)

    def test_quarantine_documented_exemption_passes(self):
        p = copy.deepcopy(self.provider)
        p["quarantine"]["exemption"] = {"kind": "SECURITY_UPDATE", "reason": "advisory ADV-0000-0000", "used": True}
        _check_quarantine(self, p)

    def test_quarantine_negatives(self):
        under_age = copy.deepcopy(self.provider)
        under_age["closure"][0]["uploadTime"] = under_age["pinnedAt"]
        cases = {
            "string flag": {"kind": "SECURITY_UPDATE", "reason": "advisory", "used": "false"},
            "missing reason": {"kind": "SECURITY_UPDATE", "used": True},
            "non-text reason": {"kind": "SECURITY_UPDATE", "reason": 1, "used": True},
            "blank reason": {"kind": "SECURITY_UPDATE", "reason": " ", "used": True},
            "other kind": {"kind": "OTHER", "reason": "advisory", "used": True},
        }
        for label, exemption in cases.items():
            p = copy.deepcopy(self.provider)
            p["quarantine"]["exemption"] = exemption
            with self.subTest(label), self.assertRaises(AssertionError):
                _check_quarantine(self, p)
        with self.subTest("under age, no exemption"), self.assertRaises(AssertionError):
            _check_quarantine(self, under_age)
        short = copy.deepcopy(self.provider)
        short["quarantine"]["minimumDays"] = 6
        with self.subTest("minimumDays below 7"), self.assertRaises(AssertionError):
            _check_quarantine(self, short)

    def test_inventory_negatives(self):
        server = "temporal_%s_linux_amd64.tar.gz" % self.provider["server"]["version"]
        dropped = copy.deepcopy(self.provider)
        gone = [e for e in dropped["closure"] if e["fileName"] == server]
        self.assertEqual(len(gone), 1)
        dropped["closure"].remove(gone[0])
        sbom = copy.deepcopy(self.sbom)
        sbom["components"] = [c for c in sbom["components"] if c["hashes"][0]["content"] != gone[0]["sha256"]]
        _check_sbom(self, dropped["closure"], sbom)  # the paired omission still agrees with itself
        with self.subTest("paired omission"), self.assertRaises(AssertionError):
            _check_inventory(self, dropped)

        long_digest = copy.deepcopy(self.provider)
        e = long_digest["closure"][0]
        e["sha256"] += "0"
        e["mirrorObject"] = "sha256/" + e["sha256"]
        with self.subTest("digest with an extra character"), self.assertRaises(AssertionError):
            _check_entries(self, long_digest["closure"])
        long_sbom = copy.deepcopy(self.sbom)
        c = [x for x in long_sbom["components"] if x["hashes"][0]["content"] + "0" == e["sha256"]][0]
        c["hashes"][0]["content"] = e["sha256"]
        with self.subTest("the same digest in the SBOM too"), self.assertRaises(AssertionError):
            _check_sbom(self, long_digest["closure"], long_sbom)

        extra = copy.deepcopy(self.sbom)
        added = copy.deepcopy(extra["components"][0])
        added["hashes"] = [{"alg": "SHA-256", "content": "0" * 64}]
        extra["components"].append(added)
        with self.subTest("SBOM-only component"), self.assertRaises(AssertionError):
            _check_sbom(self, self.closure, extra)

    def test_no_placeholders(self):
        for name in ("PROVIDER.json", "SBOM.cdx.json", "NOTICE.md"):
            text = (DOSSIER / name).read_text(encoding="utf-8")
            for ph in PLACEHOLDERS:
                self.assertNotIn(ph, text, name)


if __name__ == "__main__":
    unittest.main()
