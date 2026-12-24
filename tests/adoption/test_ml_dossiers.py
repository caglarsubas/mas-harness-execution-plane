"""Consistency checks of the ML provider dossiers (EXEC-ML-ADOPT-PINS-001).

Standard library only. Reads the dossier files by this file's own path, writes nothing and opens no socket.
The negative cases change in-memory copies only.
"""

import copy
import datetime
import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ADOPTION = ROOT / "adoption"
DOSSIERS = {"scikit-learn": "planeon.sklearn", "onnxruntime": "planeon.onnx"}
ROOT_PACKAGE = {"planeon.sklearn": "scikit-learn", "planeon.onnx": "onnxruntime"}
HEX64 = re.compile(r"[0-9a-f]{64}")
PLACEHOLDERS = ("<sklearn version>", "<onnxruntime version>", "<skl2onnx version>", "<pin date>", "UNRESOLVED",
                "pending:")
ENTRY_KEYS = ("fileName", "version", "sha256", "size", "licence", "uploadTime", "mirrorObject")
# The reviewed closures: the digests the part-2 report computed and the mirror holds (manifest CLOSURE_MANIFEST).
PINNED = {
    "scikit-learn": frozenset({
        "1f69d6385ec30e2fa6e1fdeb37c562ecabd0f713f6f3e3b58a668c5c9df9567f",
        "30cac34803d1776c14b336ae945e48ef28debfc339215acde1cc04b963ed3f7b",
        "3b4a480aa8fd54a1805b8ac10f3f91763926a74f73c0c364c10f9231854f4170",
        "3dbbf9f6e4b592a2357b854608e980fe6390d131d7a82f011a377ef2ebef7aba",
        "481caa481374e813c1b176ada14e97f1f67a4539ce9cfeb3f350d78d6370c2e8",
        "7abf381d278f31ac62487fddedc9dd42da842dce94d5d43536836ee3efdf4a2b",
        "89f23aa53c24553a2416fd4fd1ec06f74fa42b14b546d8883128813f775bbfd2",
        "9acb47f6afd73f60dc1df93bb801b472f05ff42fa6c84167d25cb206be1fbf4a",
        "e5d7b18a5b9dca241a74695f3275fa4c895a9dadc72b3d8df5fa9d1083c9b83e",
        "f1b49c82704d50f13ffae019c727b0fa4f6791a58f48f06a09c45face1be66da",
        "f55fa87b6c612ecd6b058f167c53231b1d14e412efe361d3d6e38b3631c73218",
        "fbde6962867ee75b48b0ee29b2b9372ec5d617799dbaf38e82dc0596f2f7738a",
    }),
    "onnxruntime": frozenset({
        "7634f50c427838bb021c2d66a3d1168e9d199b0607e6329399f04846d42e20b4",
        "89f23aa53c24553a2416fd4fd1ec06f74fa42b14b546d8883128813f775bbfd2",
        "99e1074c4b2197accd5073052a465361be17b89c093b8ffb6e6bd8f986c52df8",
        "d7193f7c8e4e93f444fde0262bf90af30e16fa0ad0ad44cb553c87339b23cd1c",
        "fbde6962867ee75b48b0ee29b2b9372ec5d617799dbaf38e82dc0596f2f7738a",
    }),
}
# How many requirements that hold on this platform each package's METADATA names, counted when the closures were
# computed; a package that is not listed has none.
EDGES = {"onnxruntime": 4, "scikit-learn": 5, "skl2onnx": 2, "scipy": 1, "joblib": 1, "onnx": 4, "ml-dtypes": 1}
CLOSURE_MANIFEST = "1633b332b0416ad52800439d84d0093d77f52c5af50a14dcde6c5069985f0c0d"


def _time(text):
    return datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))


def _load(name, path):
    return json.loads((ADOPTION / name / path).read_text(encoding="utf-8"))


def _digest(case, value):
    case.assertIsInstance(value, str)
    case.assertIsNotNone(HEX64.fullmatch(value), value)


def _required(provider):
    """The purl of each artifact a dossier must hold, from the record's own versions; the root package first."""
    out = ["pkg:pypi/%s@%s" % (ROOT_PACKAGE[provider["moduleId"]], provider["version"])]
    if "converter" in provider:
        out.append("pkg:pypi/%s@%s" % (provider["converter"]["package"], provider["converter"]["version"]))
    return out


def _check_entries(case, name, closure):
    case.assertTrue(closure)
    for e in closure:
        for key in ENTRY_KEYS:
            case.assertIn(key, e, (name, e.get("fileName")))
        _digest(case, e["sha256"])
        case.assertIsInstance(e["size"], int)
        case.assertGreater(e["size"], 0)
        case.assertTrue(e["licence"]["expression"])
        case.assertEqual(e["mirrorObject"], "sha256/" + e["sha256"])
        case.assertTrue(e["fileName"].endswith(".whl"), "no sdist: " + e["fileName"])
        _time(e["uploadTime"])
    case.assertEqual(len({e["sha256"] for e in closure}), len(closure))


def _check_inventory(case, name, provider):
    closure = provider["closure"]
    case.assertEqual({e["sha256"] for e in closure}, PINNED[name])
    manifests = [m for m in provider["mirror"]["manifests"] if m["sha256"] == CLOSURE_MANIFEST]
    case.assertEqual(len(manifests), 1)
    case.assertEqual(manifests[0]["entries"], len(PINNED["scikit-learn"] | PINNED["onnxruntime"]))
    for purl in _required(provider):
        case.assertEqual(len([e for e in closure if e.get("purl") == purl]), 1, purl)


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
        case.assertEqual((c["name"], c["version"]), (e["fileName"], e["version"]))
        case.assertEqual(c["licenses"], [{"expression": e["licence"]["expression"]}])
        case.assertEqual(c["purl"], e["purl"])
        case.assertEqual(sorted((p["name"], p["value"]) for p in c["properties"]),
                         [("planeon:mirrorObject", e["mirrorObject"]), ("planeon:size", str(e["size"])),
                          ("planeon:uploadTime", e["uploadTime"])])


def _check_licences(case, closure, notice):
    """Record against itself and against the notice's table and first notes. Limits, left to review: a free
    sentence that is added to a notice or to SAFE-FORMAT.md and contradicts the rest, or one that is removed or weakened
    and that no test here names; the truth of a basis, of a licence file's digest and of a requirement's text, because
    the wheels are not here. Of the requirements only the number is held: one exchanged for another is not seen."""
    pins = {e["package"]: e["version"] for e in closure}
    table = [x for x in notice.splitlines() if x.lstrip().startswith("| ")]
    for x in table:
        case.assertTrue(x.startswith("| ") and x.endswith(" |"), x[:80])
    rows = [x[2:-2].split(" | ") for x in table][1:]
    case.assertEqual(sorted(x[0] for x in rows), sorted(e["fileName"] for e in closure))
    case.assertEqual({e["package"]: len(e["requires"]) for e in closure}, {p: EDGES.get(p, 0) for p in pins})
    for e in closure:
        licence = e["licence"]
        case.assertTrue(licence["basis"].strip(), e["fileName"])
        case.assertIs(licence.get("derived", False), licence["basis"].startswith("derived"), e["fileName"])
        for r in e["requires"]:
            case.assertIs(r["met"], True, r["requirement"])
            case.assertEqual(r["pinned"], pins[r["package"]], r["requirement"])
        files = "; ".join("%s (sha256 %s, %d B)" % (f["member"], f["sha256"], f["size"]) for f in licence["files"])
        row = [x for x in rows if x[0] == e["fileName"]][0]
        want = [licence["expression"], licence["basis"], files or "none in the wheel"]
        case.assertEqual(row[1:], want, e["fileName"])
        if licence["basis"].startswith("derived: "):
            note = "- %s: %s." % (e["package"], licence["basis"])
            case.assertEqual(len([x for x in notice.splitlines() if x.startswith(note)]), 1, e["fileName"])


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


class MlDossiersTest(unittest.TestCase):
    def test_identity_and_state(self):
        for name, module in DOSSIERS.items():
            p = _load(name, "PROVIDER.json")
            self.assertEqual(p["moduleId"], module)
            self.assertEqual(p["role"], "BASELINE")
            self.assertIs(p["selectable"], False)
            self.assertEqual(p["evidenceState"], "PACKET_PUBLISHED")
            self.assertNotIn("READY", json.dumps(p))

    def test_closure_entries(self):
        for name in DOSSIERS:
            _check_entries(self, name, _load(name, "PROVIDER.json")["closure"])

    def test_inventory(self):
        for name in DOSSIERS:
            _check_inventory(self, name, _load(name, "PROVIDER.json"))

    def test_sbom_matches_record(self):
        for name in DOSSIERS:
            _check_sbom(self, _load(name, "PROVIDER.json")["closure"], _load(name, "SBOM.cdx.json"))

    def test_licences_match_notice(self):
        for name in DOSSIERS:
            notice = (ADOPTION / name / "NOTICE.md").read_text(encoding="utf-8")
            _check_licences(self, _load(name, "PROVIDER.json")["closure"], notice)

    def test_sbom_names_the_module(self):
        for name, module in DOSSIERS.items():
            c = _load(name, "SBOM.cdx.json")["metadata"]["component"]
            self.assertEqual((c["name"], c["version"]), (module, _load(name, "PROVIDER.json")["version"]))

    def test_licence_terms_that_must_stay(self):
        for name, terms in {"onnxruntime": ("GPL-3.0-or-later WITH GCC-exception-3.1",),
                            "scikit-learn": ("GPL-3.0-or-later WITH GCC-exception-3.1", "CC-BY-NC-SA-4.0",
                                             "CC0-1.0")}.items():
            e, = [x for x in _load(name, "PROVIDER.json")["closure"] if x["package"] == name]
            for term in terms:
                self.assertIn(term, e["licence"]["expression"].split(" AND "))

    def test_sklearn_notice_names_open_licences(self):
        lines = (ADOPTION / "scikit-learn" / "NOTICE.md").read_text(encoding="utf-8").splitlines()
        for prefix, phrases in {
                "- scikit-learn, test data with terms of its own: ": (
                    "sklearn/datasets/tests/data/openml/id_42074",
                    "'CC BY-NC-SA 4.0', a NON-COMMERCIAL, share-alike term",
                    "4fcb215595bb8223321943f0df50f5a5013445bf1819d53d3cb5bfa90d9e79c0",
                    "f623e777c0a36ae6c82fae10a7c2088cb383298ea244595bf8dc95449c9be4c4", "not a licence file"),
                "- scikit-learn, condition on that test data: ": (
                    "decide on sklearn/datasets/tests/data/openml/id_42074 first", "needs its own record"),
                "- scipy, conditions ": ("GPL-3.0 text with the GCC exception", "LGPL-2.1 text", "source access"),
                "- scipy, open: ": ("were not checked",),
                "- Listed, not read; the terms may be wider than the expression: ": (
                    "ml_dtypes LICENSE.eigen", "COPYING_QHULL.txt", "LICENSE_DOP", "_uarray/LICENSE",
                    "_duccfft/LICENSE.md", "onnx NOTICE", "skl2onnx NOTICE")}.items():
            hit = [x for x in lines if x.startswith(prefix)]
            self.assertEqual(len(hit), 1, prefix)
            for phrase in phrases:
                self.assertIn(phrase, hit[0])

    def test_quarantine(self):
        for name in DOSSIERS:
            _check_quarantine(self, _load(name, "PROVIDER.json"))

    def test_quarantine_documented_exemption_passes(self):
        for name in DOSSIERS:
            p = _load(name, "PROVIDER.json")
            p["quarantine"]["exemption"] = {"kind": "SECURITY_UPDATE", "reason": "advisory ADV-0000-0000", "used": True}
            _check_quarantine(self, p)

    def test_quarantine_negatives(self):
        cases = {
            "string flag": {"kind": "SECURITY_UPDATE", "reason": "advisory", "used": "false"},
            "missing reason": {"kind": "SECURITY_UPDATE", "used": True},
            "non-text reason": {"kind": "SECURITY_UPDATE", "reason": 1, "used": True},
            "blank reason": {"kind": "SECURITY_UPDATE", "reason": " ", "used": True},
            "other kind": {"kind": "OTHER", "reason": "advisory", "used": True},
        }
        for name in DOSSIERS:
            base = _load(name, "PROVIDER.json")
            for label, exemption in cases.items():
                p = copy.deepcopy(base)
                p["quarantine"]["exemption"] = exemption
                with self.subTest((name, label)), self.assertRaises(AssertionError):
                    _check_quarantine(self, p)
            under_age = copy.deepcopy(base)
            under_age["closure"][0]["uploadTime"] = under_age["pinnedAt"]
            with self.subTest((name, "under age, no exemption")), self.assertRaises(AssertionError):
                _check_quarantine(self, under_age)
            short = copy.deepcopy(base)
            short["quarantine"]["minimumDays"] = 6
            with self.subTest((name, "minimumDays below 7")), self.assertRaises(AssertionError):
                _check_quarantine(self, short)

    def test_inventory_negatives(self):
        for name in DOSSIERS:
            provider = _load(name, "PROVIDER.json")
            sbom = _load(name, "SBOM.cdx.json")
            root = _required(provider)[0]
            dropped = copy.deepcopy(provider)
            gone = [e for e in dropped["closure"] if e["purl"] == root]
            self.assertEqual(len(gone), 1)
            dropped["closure"].remove(gone[0])
            paired = copy.deepcopy(sbom)
            paired["components"] = [c for c in paired["components"] if c["hashes"][0]["content"] != gone[0]["sha256"]]
            _check_sbom(self, dropped["closure"], paired)  # the paired omission still agrees with itself
            with self.subTest((name, "paired omission")), self.assertRaises(AssertionError):
                _check_inventory(self, name, dropped)

            long_digest = copy.deepcopy(provider)
            e = long_digest["closure"][0]
            e["sha256"] += "0"
            e["mirrorObject"] = "sha256/" + e["sha256"]
            with self.subTest((name, "digest with an extra character")), self.assertRaises(AssertionError):
                _check_entries(self, name, long_digest["closure"])
            long_sbom = copy.deepcopy(sbom)
            c = [x for x in long_sbom["components"] if x["hashes"][0]["content"] + "0" == e["sha256"]][0]
            c["hashes"][0]["content"] = e["sha256"]
            for p in c["properties"]:
                if p["name"] == "planeon:mirrorObject":
                    p["value"] = e["mirrorObject"]
            with self.subTest((name, "the same digest in the SBOM too")), self.assertRaises(AssertionError):
                _check_sbom(self, long_digest["closure"], long_sbom)

            extra = copy.deepcopy(sbom)
            added = copy.deepcopy(extra["components"][0])
            added["hashes"] = [{"alg": "SHA-256", "content": "0" * 64}]
            extra["components"].append(added)
            with self.subTest((name, "SBOM-only component")), self.assertRaises(AssertionError):
                _check_sbom(self, provider["closure"], extra)

    def test_converter_in_sklearn_closure(self):
        p = _load("scikit-learn", "PROVIDER.json")
        self.assertIn("skl2onnx", {e["package"] for e in p["closure"]})
        self.assertEqual(p["converter"]["package"], "skl2onnx")

    def test_safe_format(self):
        text = (ADOPTION / "scikit-learn" / "SAFE-FORMAT.md").read_text(encoding="utf-8")
        for phrase in ("ONNX only", "Pickle and joblib loading is denied", "numeric-equivalence record",
                       "does not cover is refused"):
            self.assertIn(phrase, text)

    def test_onnxruntime_notice_names_telemetry(self):
        lines = (ADOPTION / "onnxruntime" / "NOTICE.md").read_text(encoding="utf-8").splitlines()
        for prefix, phrases in {
                "- onnxruntime, conditions for a packet that ships or mirrors the wheel or passes a copy on: ": (
                    "add the GPL-3.0 text and the GCC exception for the libstdc++ part",),
                "- onnxruntime, telemetry: ": (
                    "on by default, by the maker's own document in the wheel", "holds a telemetry client",
                    "mobile.events.data.microsoft.com", "seen as strings in the files, not run",
                    "(a) a stored device identifier", "(b) a local SQLite database", "(c) an HTTPS upload path",
                    "(d) field names, among others,", "error codes and error text", "run counts and durations",
                    "Whether it sends, and what, is not measured."),
                "- onnxruntime, the maker's statement on telemetry (read, not measured): ": (
                    "onnxruntime/Privacy.md (6,571 B, sha256 "
                    "ea592b16d154ff2de759ba5210350c64593c378c1bbd0a2aa4ddef777edbf358)",
                    "telemetry is on by default in the official builds",
                    "ORT_DISABLE_TELEMETRY=1, set before the runtime initialises",
                    "holds back only non-essential events",
                    "counts as consent", "must give its users notice"),
                "- onnxruntime, conditions for a packet that installs or runs the wheel: ": (
                    "must switch the telemetry off, deny outbound traffic and test both",
                    "ORT_DISABLE_TELEMETRY with the value 1 in the environment of the process, before it starts",
                    "disable_telemetry_events alone never counts as a switch", "their effect not measured: ",
                    "must also look into the cache folder", "Keep onnxruntime/Privacy.md",
                    "its users must be told")}.items():
            hit = [x for x in lines if x.startswith(prefix)]
            self.assertEqual(len(hit), 1, prefix)
            for phrase in phrases:
                self.assertIn(phrase, hit[0])

    def test_no_placeholders(self):
        paths = [ADOPTION / name / f for name in DOSSIERS for f in ("PROVIDER.json", "SBOM.cdx.json", "NOTICE.md")]
        paths.append(ADOPTION / "scikit-learn" / "SAFE-FORMAT.md")
        for path in paths:
            text = path.read_text(encoding="utf-8")
            for ph in PLACEHOLDERS:
                self.assertNotIn(ph, text, str(path.relative_to(ROOT)))


if __name__ == "__main__":
    unittest.main()
