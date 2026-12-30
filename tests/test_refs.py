"""Which code file references which: Nix, Lua, Python, JavaScript, C, shell and HTML, resolved to real files."""
import os
import pathlib
import tempfile
import unittest

from glance import refs


class Refs(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = pathlib.Path(self.tmp.name, "proj")
        files = {
            "flake.nix": "{ outputs = _: { nixosModules.x = import ./modules/x.nix; }; }",
            "modules/x.nix": "{ imports = [ ./y.nix ../pkgs ]; # ./not-a-ref.nix\n}",
            "modules/y.nix": "{ }",
            "pkgs/default.nix": "{ callPackage }: callPackage ./tool { }",
            "pkgs/tool/default.nix": "{ }",
            "init.lua": 'local a = require("plugins.a")\nlocal b = require "util"\n-- require("gone")\ndofile("extra.lua")',
            "lua/plugins/a.lua": "return {}",
            "lua/util/init.lua": "return {}",
            "extra.lua": "",
            "app/__init__.py": "",
            "app/main.py": "from . import helpers\nfrom .models import User\nimport app.db as db\nimport os\n",
            "app/helpers.py": "",
            "app/models.py": "",
            "app/db.py": "",
            "web/index.html": '<script src="app.js"></script><link href="style.css" rel="stylesheet"><a href="https://x.org">',
            "web/app.js": 'import {x} from "./lib";\nconst y = require("./util.js");\nimport("react");\n',
            "web/lib.js": "",
            "web/util.js": "",
            "web/style.css": "",
            "src/m.c": '#include "m.h"\n#include <stdio.h>\n',
            "src/m.h": "",
            "run.sh": "source ./env.sh\n. lib/common.sh\nsource $HOME/x\n",
            "env.sh": "",
            "lib/common.sh": "",
        }
        for name, text in files.items():
            f = self.p / name
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(text)

    def tearDown(self):
        self.tmp.cleanup()

    def test_edges(self):
        d = refs.references(str(self.p / "init.lua"))
        self.assertEqual(d["root"], str(self.p))   # flake.nix marks the project
        rel = lambda x: os.path.relpath(x, self.p)
        got = sorted((rel(a), rel(b)) for a, b in d["edges"])
        want = sorted([
            ("flake.nix", "modules/x.nix"), ("modules/x.nix", "modules/y.nix"), ("modules/x.nix", "pkgs/default.nix"),
            ("pkgs/default.nix", "pkgs/tool/default.nix"),
            ("init.lua", "lua/plugins/a.lua"), ("init.lua", "lua/util/init.lua"), ("init.lua", "extra.lua"),
            ("app/main.py", "app/__init__.py"), ("app/main.py", "app/helpers.py"), ("app/main.py", "app/models.py"),
            ("app/main.py", "app/db.py"),
            ("web/index.html", "web/app.js"), ("web/index.html", "web/style.css"),
            ("web/app.js", "web/lib.js"), ("web/app.js", "web/util.js"),
            ("src/m.c", "src/m.h"),
            ("run.sh", "env.sh"), ("run.sh", "lib/common.sh"),
        ])
        self.assertEqual(got, want)

    def test_cached_until_the_file_changes(self):
        f = str(self.p / "web" / "app.js")
        first = refs.raw_refs(f)
        self.assertIs(refs.raw_refs(f), first)
        st = os.stat(f)
        (self.p / "web" / "app.js").write_text('import "./lib.js";\n')
        os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000_000))
        self.assertEqual(refs.raw_refs(f), [("js", "./lib.js")])

    def test_whole_home_is_not_read(self):
        self.assertEqual(refs.references(os.path.expanduser("~"))["edges"], [])


if __name__ == "__main__":
    unittest.main()
