"""Optional offline loader probe: point CODEX_DESKTOP_EXE at the bundled codex.exe."""
import os
from pathlib import Path
import subprocess
import tempfile
import tomllib
import unittest


ROLE = Path(__file__).resolve().parents[1] / "examples" / "gemini_liaison.toml"
CLI = os.environ.get("CODEX_DESKTOP_EXE") or os.environ.get("CODEX_APP_RUNTIME_CLI_PATH")


class LiaisonRoleTest(unittest.TestCase):
    def test_example_metadata(self):
        role = tomllib.loads(ROLE.read_text(encoding="utf-8"))
        self.assertEqual(role["name"], "gemini_liaison")
        self.assertNotIn("nickname_candidates", role)
        self.assertNotIn("model", role)  # Portable role inherits the host model.
        self.assertEqual(role["model_reasoning_effort"], "low")
        self.assertIn("Gemini 联络员", role["description"])
        self.assertTrue(role["developer_instructions"].strip())

    @unittest.skipUnless(CLI, "set CODEX_DESKTOP_EXE to test the desktop role loader")
    def test_desktop_loader(self):
        # The 0.171.0-alpha.13.2 app-server logs skipped roles but still exits 0.
        # Closed stdin means no RPC requests, threads, or model turns.
        with tempfile.TemporaryDirectory(prefix="liaison-role-") as folder:
            root = Path(folder)
            home = root / "codex-home"
            agents = home / "agents"
            agents.mkdir(parents=True)
            env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "PATH", "ComSpec", "PATHEXT")
                   if k in os.environ}
            env.update(CODEX_HOME=str(home), HOME=folder, USERPROFILE=folder,
                       APPDATA=str(root / "roaming"), LOCALAPPDATA=str(root / "local"),
                       TEMP=folder, TMP=folder)

            def diagnostics():
                proc = subprocess.run([CLI, "app-server", "--stdio"], env=env, cwd=root,
                                      stdin=subprocess.DEVNULL, capture_output=True,
                                      encoding="utf-8", timeout=20)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                return proc.stderr

            source = ROLE.read_text(encoding="utf-8")
            (agents / ROLE.name).write_text(source, encoding="utf-8")
            self.assertNotIn("Ignoring malformed agent role definition", diagnostics())

            # A duplicate warning is positive evidence that the example was discovered.
            control = agents / "zz-control.toml"
            control.write_text(source, encoding="utf-8")
            duplicate = "duplicate agent role name `gemini_liaison`"
            self.assertIn(duplicate, diagnostics())

            control.write_text('nickname_candidates = ["Gemini 联络员"]' + "\n" + source, encoding="utf-8")
            warnings = diagnostics()
            self.assertIn(f"{control.name}.nickname_candidates may only contain ASCII", warnings)
            self.assertNotIn(duplicate, warnings)


if __name__ == "__main__":
    unittest.main()
