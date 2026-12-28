"""Cold native installs, source selection and desktop launch safety."""

import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[2]
ROOT = REPO / "plugins" / "codex-memory-guard"
sys.path.insert(0, str(ROOT / "scripts"))
import codex_memory_guard as cli
from cmg import __version__, desktop_entry, watch
from cmg.toml_edit import default_codex_dir


class NativeInstallTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve() / "profile with spaces"
        env = patch.dict(os.environ, {"CODEX_HOME": str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        self.cache = self.home / "plugins/cache/community-plugins/codex-memory-guard"
        self.package = self.make_version(__version__)
        self.config = self.home / "config.toml"
        self.config.write_text('[plugins."codex-memory-guard@community-plugins"]\nenabled=true\n')

    def make_version(self, version):
        root = self.cache / version
        (root / ".codex-plugin").mkdir(parents=True)
        (root / ".codex-plugin/plugin.json").write_text(json.dumps({
            "name": "codex-memory-guard", "version": version}))
        (root / "scripts/cmg").mkdir(parents=True)
        (root / "scripts/codex_memory_guard.py").write_text("# placeholder for path checks")
        return root

    def test_native_manifest_selects_only_the_runtime_bundle(self):
        catalog = json.loads((REPO / ".agents/plugins/marketplace.json").read_text(encoding="utf8"))
        self.assertEqual(catalog["name"], "community-plugins")
        entry, = [p for p in catalog["plugins"] if p["name"] == "codex-memory-guard"]
        self.assertEqual(entry["name"], "codex-memory-guard")
        self.assertEqual(entry["source"]["source"], "local")
        bundle = (REPO / entry["source"]["path"]).resolve()
        self.assertEqual(bundle, ROOT.resolve())
        manifest = json.loads((bundle / ".codex-plugin/plugin.json").read_text(encoding="utf8"))
        self.assertEqual(manifest["scripts"], "./scripts/")
        self.assertTrue((bundle / manifest["scripts"] / "codex_memory_guard.py").is_file())
        for name in [".codex-plugin/plugin.json", "scripts/cmg/desktop_entry.py", "README.md",
                     "LICENSE", "skills/codex-memory-guard/SKILL.md"]:
            self.assertTrue((bundle / name).is_file(), name)
        for excluded in [".git", ".agents", "tests"]:
            self.assertFalse((bundle / excluded).exists())

    def test_custom_home_and_exact_cache_identity(self):
        self.assertEqual(default_codex_dir(), self.home)
        self.assertEqual(desktop_entry.market_name(self.package, self.home), "community-plugins")
        self.assertIsNone(desktop_entry.market_name(self.package / "scripts", self.home))
        self.assertIsNone(desktop_entry.market_name(self.package, self.home.parent))
        self.assertIsNone(desktop_entry.market_name(self.cache.parent / "other/1", self.home))
        self.assertIsNone(desktop_entry.script_for(self.home, "../community-plugins"))

    def test_watcher_checks_its_own_source_only(self):
        with patch.object(watch, "__file__", str(self.package / "scripts/cmg/watch.py")):
            self.assertTrue(watch._enabled())
            self.config.write_text('[plugins."codex-memory-guard@personal"]\nenabled=true\n'
                                   '[plugins."codex-memory-guard@community-plugins"]\nenabled=false\n')
            self.assertFalse(watch._enabled())
            self.config.write_text('[plugins."codex-memory-guard@other"]\nenabled=true\n')
            self.assertFalse(watch._enabled())

    def test_native_install_does_not_create_a_personal_copy(self):
        out = io.StringIO()
        before = self.config.read_bytes()
        with patch.object(cli, "PLUGIN_ROOT", self.package), patch.object(cli, "install_plugin") as legacy, \
                patch.object(cli, "uninstall_plugin") as remove, contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["install", "--json"]), 0)
            self.assertEqual(json.loads(out.getvalue())["plugin"], "codex-memory-guard@community-plugins")
            with self.assertRaisesRegex(SystemExit, "codex plugin remove codex-memory-guard@community-plugins"):
                cli.main(["uninstall"])
            self.config.write_text('[plugins."codex-memory-guard@personal"]\nenabled=true\n')
            with self.assertRaisesRegex(SystemExit, "Enable"):
                cli.main(["install"])
            legacy.assert_not_called()
            remove.assert_not_called()
        self.assertIn(b"@community-plugins", before)
        self.assertTrue(self.package.exists())
        self.assertFalse((self.home / "memory-guard").exists())

    def test_upgrade_ambiguity_mismatch_and_removal(self):
        get = lambda: desktop_entry.script_for(self.home, "community-plugins")
        self.assertEqual(get(), self.package / "scripts/codex_memory_guard.py")
        later = self.make_version("9.0.0")
        self.assertIsNone(get())
        shutil.rmtree(self.package)
        self.assertEqual(get(), later / "scripts/codex_memory_guard.py")
        path = later / ".codex-plugin/plugin.json"
        path.write_text('{"name":"other","version":"9.0.0"}')
        self.assertIsNone(get())
        path.write_text('{"name":"codex-memory-guard","version":"8.0.0"}')
        self.assertIsNone(get())
        path.write_text('invalid')
        self.assertIsNone(get())
        shutil.rmtree(later)
        self.assertIsNone(get())

    @unittest.skipUnless(os.name == "nt", "Windows desktop registration")
    def test_registration_uses_stable_entry_not_a_version_number(self):
        from cmg import activation
        sid = "S-1-5-21-1234"
        registered = []
        def record(args):
            import xml.etree.ElementTree as et
            registered.append(et.fromstring(Path(args[args.index("/XML")+1]).read_text(encoding="utf16")))
        with patch.object(activation, "__file__", str(self.package / "scripts/cmg/activation.py")), \
                patch.object(activation, "user_sid", return_value=sid), \
                patch.object(activation, "_registered", side_effect=lambda name: registered[-1] if registered else None), \
                patch.object(activation, "_register_change", side_effect=record) as change:
            self.assertFalse(activation.configure("status")["enabled"])
            self.assertFalse((self.home / "memory-guard").exists())
            self.assertTrue(activation.configure("enable")["enabled"])
            entry = self.home / "memory-guard/desktop-community-plugins.py"
            self.assertEqual(entry.read_bytes(), Path(desktop_entry.__file__).read_bytes())
            args = registered[0].findtext(".//{*}Arguments")
            self.assertIn(str(entry), args)
            self.assertNotIn("--apply", args)
            self.assertTrue(activation.configure("enable")["enabled"])
            change.assert_called_once()
            registered[0].find(".//{*}Arguments").text = "unrelated"
            with self.assertRaises(RuntimeError):
                activation.configure("disable")
            change.assert_called_once()

    @unittest.skipUnless(os.name == "nt", "Windows desktop registration")
    def test_unrelated_file_is_preserved(self):
        from cmg import activation
        f = self.home / "memory-guard/desktop-community-plugins.py"
        f.parent.mkdir()
        f.write_text("# unrelated")
        with patch.object(activation, "__file__", str(self.package / "scripts/cmg/activation.py")):
            with self.assertRaisesRegex(RuntimeError, "unrelated"):
                activation._entrypoint("enable")
        self.assertEqual(f.read_text(), "# unrelated")
