import importlib.util, json, os, shutil, stat, tempfile, threading, unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location("dev", Path(__file__).parents[1] / "dev.py")
dev = importlib.util.module_from_spec(SPEC); SPEC.loader.exec_module(dev)

class Fake:
    def __init__(self): self.listen = {}; self.maps = {}; self.active = set(); self.calls = []; self.cmdline = None
    def listeners(self): return self.listen
    def tailscale_addresses(self): return {"100.64.0.1", "fd7a:115c:a1e0::1234:5678"}
    def mapping(self, port): return self.maps.get(port)
    def unit_active(self, unit): return unit in self.active
    def http_ready(self, url): return True
    def listener_cmdline(self, port): return self.cmdline
    def command(self, argv, **kw):
        self.calls.append(argv)
        class R: returncode=0; stdout=""
        return R()

class DevCoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.store = dev.Store(Path(self.tmp.name)/"state", Path(self.tmp.name)/"public"/"catalog.json"); self.fake = Fake()
    def tearDown(self): self.tmp.cleanup()
    def session(self, name="app", port=4100, mode="owned", state="ready"):
        return {"name":name,"mode":mode,"state":state,"port":port,"url":dev.url_for(port),"target":dev.target_for(port),"unit":dev.unit_for(name),"created_at":dev.now(),"last_error":None}
    def test_names(self):
        self.assertEqual(dev.validate_name("good-name9"), "good-name9")
        for n in ("Bad", "a_", "", "1a", "a"*41):
            with self.assertRaises(dev.DevError): dev.validate_name(n)
    def test_placeholders_are_exact(self):
        self.assertEqual(dev.replace_placeholders(["{host}", "x{port}", "{port}", "{url}", "{no}"], 4102), ["127.0.0.1", "x{port}", "4102", dev.url_for(4102), "{no}"])
    def test_environment_is_explicit(self):
        e = dev.build_environment(4101, ["X=y"], {"PATH":"p", "HOME":"h", "SECRET":"no"})
        self.assertEqual(e["X"], "y"); self.assertNotIn("SECRET", e); self.assertEqual(e["HOST"], "127.0.0.1")
        with self.assertRaises(dev.DevError): dev.build_environment(4101, ["PORT=9999"], {})
    def test_environment_preserves_vite_host_allowlist_with_explicit_override(self):
        key = "__VITE_ADDITIONAL_SERVER_ALLOWED_HOSTS"
        caller = {key: dev.HOSTNAME}
        self.assertEqual(dev.build_environment(4101, [], caller)[key], dev.HOSTNAME)
        self.assertEqual(dev.build_environment(4101, [f"{key}=preview.example"], caller)[key], "preview.example")
    def test_run_parser_default_cpu_and_separator(self):
        args = dev.parse_args(["run", "app", "--", "echo", "hello"])
        self.assertEqual(args.cpu, "200%")
        self.assertEqual(args.ttl, dev.DEFAULT_TTL)
        self.assertEqual(args.command, ["echo", "hello"])
        self.assertEqual(dev.parse_args(["auto", "app", "--", "echo"]).ttl, dev.DEFAULT_TTL)
        self.assertEqual(dev.parse_args(["expose", "app", "4105"]).ttl, dev.DEFAULT_TTL)
    def test_run_parser_accepts_options_after_name(self):
        args = dev.parse_args(["run", "app", "--env", "X=y", "--cpu", "150", "--", "echo"])
        self.assertEqual(args.env, ["X=y"])
        self.assertEqual(args.cpu, "150%")
        self.assertEqual(args.command, ["echo"])
    def test_caller_timeout_covers_both_readiness_phases(self):
        self.assertGreater(dev.START_TIMEOUT, dev.READY_TIMEOUT * 2)
    def test_allocation_skips_sessions_listeners_and_foreign_maps(self):
        self.fake.listen = {4101:{"127.0.0.1"}}; self.fake.maps[4102] = "http://foreign"
        self.assertEqual(dev.allocate([self.session(port=4100)], self.fake.listen, self.fake.mapping), 4103)
    def test_capacity_and_exhaustion(self):
        with self.assertRaises(dev.CapacityError): dev.allocate([self.session(str(i)+"a", 4100+i) for i in range(2)], {}, lambda p:None)
        with self.assertRaises(dev.CapacityError): dev.allocate([], {p:{"127.0.0.1"} for p in range(4100,4200)}, lambda p:None)
        for i in range(2): self.store.write(self.session(chr(97+i), 4100+i))
        with self.assertRaises(dev.CapacityError): dev.reserve(self.store, self.fake, "adopted", "adopted", 4105)
    def test_resource_override_bounds(self):
        self.assertEqual(dev.parse_size("2G"), "2G")
        for value in ("63M", "3G", "9999M"):
            with self.assertRaises(Exception): dev.parse_size(value)
    def test_ttl_parser_and_unit_properties(self):
        self.assertEqual(dev.parse_ttl("8h"), 28800)
        self.assertIsNone(dev.parse_ttl("off"))
        for value in ("4m", "25h", "8", "0h"):
            with self.assertRaises(Exception): dev.parse_ttl(value)
        args = dev.parse_args(["run", "app", "--ttl", "2h", "--", "echo"])
        command = dev.unit_command(args, "app", "/tmp")
        self.assertIn("--slice=windydev.slice", command)
        self.assertIn("--property=RuntimeMaxSec=7200s", command)
        args = dev.parse_args(["run", "app", "--ttl", "off", "--", "echo"])
        self.assertFalse(any("RuntimeMaxSec" in item for item in dev.unit_command(args, "app", "/tmp")))
    def test_lock_contention_allocates_different_ports(self):
        got=[]
        def work(name):
            with self.store.lock(): got.append(dev.reserve(self.store,self.fake,name,"owned")["port"])
        a=threading.Thread(target=work,args=("one",)); b=threading.Thread(target=work,args=("two",)); a.start(); b.start(); a.join(); b.join()
        self.assertEqual(sorted(got), [4100,4101])
    def test_private_state_and_catalog_modes(self):
        self.store.ensure(); self.store.write(self.session()); self.fake.listen={4100:{"127.0.0.1"}}; self.fake.active.add(dev.unit_for("app")); self.fake.maps[4100]=dev.target_for(4100)
        dev.catalog(self.store,self.fake)
        self.assertEqual(stat.S_IMODE(self.store.path("app").stat().st_mode),0o600)
        self.assertEqual(stat.S_IMODE(self.store.catalog.stat().st_mode),0o600)
    def test_unknown_schema_rejected(self):
        self.store.ensure(); self.store.path("app").write_text('{"schema_version":2,"name":"app"}')
        with self.assertRaises(dev.DevError): self.store.read("app")
    def test_v2_auto_state_allows_pending_then_distinct_backend(self):
        s = dev.reserve(self.store, self.fake, "auto-app", "owned", source="auto", ttl=3600,
                        cwd="/tmp/app", project_id="/tmp/app", argv=[], environment={})
        self.assertIsNone(s["backend_port"]); self.assertIsNone(s["target"])
        s["backend_port"] = 3000; s["target"] = dev.target_for(3000); s["state"] = "ready"
        self.store.write(s)
        self.fake.listen = {3000:{"127.0.0.1"}}
        self.fake.active.add(s["unit"]); self.fake.maps[s["port"]] = s["target"]
        self.assertTrue(dev.ready_record(self.store.read("auto-app"), self.fake))
        self.assertNotEqual(s["port"], s["backend_port"])
    def test_discover_backend_requires_one_safe_ready_listener(self):
        class Process:
            pid = 123
            def poll(me): return None
        self.fake.owned_listeners = lambda pid: {3000:{"127.0.0.1"}}
        self.assertEqual(dev.discover_backend(self.fake, Process(), timeout=1, sleep=lambda _:None), 3000)
        self.fake.owned_listeners = lambda pid: {3000:{"0.0.0.0"}}
        with self.assertRaises(dev.DevError): dev.discover_backend(self.fake, Process(), timeout=1, sleep=lambda _:None)
        self.fake.owned_listeners = lambda pid: {3000:{"127.0.0.1"},5173:{"127.0.0.1"}}
        with self.assertRaises(dev.DevError): dev.discover_backend(self.fake, Process(), timeout=1, sleep=lambda _:None)

    def test_auto_state_without_backend_only_allows_pending_or_terminal_states(self):
        session = dev.reserve(self.store, self.fake, "auto-app", "owned", source="auto")
        for state in ("reserved", "starting", "stopped", "failed", "publishing", "ready"):
            with self.subTest(state=state):
                session["state"] = state
                self.store.write(session)
                if state in ("publishing", "ready"):
                    with self.assertRaises(dev.DevError):
                        self.store.read("auto-app")
                else:
                    self.assertIsNone(self.store.read("auto-app")["target"])

    def test_failed_auto_without_backend_can_be_cleaned_up(self):
        for action in ("gc", "stop", "replace"):
            with self.subTest(action=action):
                session = dev.reserve(self.store, self.fake, "auto-app", "owned", source="auto",
                                      project_id=os.path.realpath(os.getcwd()))
                session.update(state="failed", last_error="backend exited before discovery")
                self.store.write(session)
                self.fake.maps[session["port"]] = dev.target_for(9999)
                if action == "gc":
                    dev.reconcile(self.store, self.fake, destructive=True)
                elif action == "stop":
                    dev.cmd_stop("auto-app", self.store, self.fake)
                else:
                    args = SimpleNamespace(name="auto-app", replace=True)
                    with patch.object(dev, "cmd_run") as run:
                        dev.cmd_auto(args, self.store, self.fake)
                        run.assert_called_once_with(args, self.store, self.fake, source="auto")
                self.assertIsNone(self.store.read("auto-app"))
                self.assertFalse(any(c[:2] == ["tailscale", "serve"] for c in self.fake.calls))
                self.assertEqual(self.fake.maps.pop(session["port"]), dev.target_for(9999))
    def test_non_object_state_rejected(self):
        self.store.ensure()
        for raw in ("[]", "null", '"text"'):
            self.store.path("app").write_text(raw)
            with self.assertRaises(dev.DevError): self.store.read("app")
    def test_state_requires_catalog_fields(self):
        for field in ("created_at", "url"):
            bad = self.session(); bad.pop(field); self.store.write(bad)
            with self.assertRaises(dev.DevError): self.store.read("app")
            self.store.remove("app")
    def test_malformed_private_state_cannot_break_catalog(self):
        self.store.ensure(); self.store.path("app").write_text('{"schema_version":1,"name":"app"}')
        self.assertEqual(dev.catalog(self.store, self.fake)["sessions"], [])
    def test_malformed_private_state_fails_closed_for_allocation_and_gc(self):
        self.store.ensure(); self.store.path("app").write_text('not json')
        with self.assertRaises(dev.DevError): dev.reserve(self.store, self.fake, "new", "owned")
        with self.assertRaises(dev.DevError): dev.reconcile(self.store, self.fake, True)
    def test_invalid_state_rejected(self):
        bad = self.session(); bad["state"] = "anything"
        with self.assertRaises(dev.DevError): self.store.write(bad)
    def test_adopted_reservation_allows_only_the_intended_listener(self):
        self.fake.listen = {4105:{"127.0.0.1"}}
        s = dev.reserve(self.store, self.fake, "adopted", "adopted", 4105)
        self.assertEqual(s["port"], 4105)
    def test_catalog_is_sanitized(self):
        s=self.session(); s.update(argv=["secret"],environment={"TOKEN":"x"},cwd="/secret",serve_pid=7)
        self.store.write(s); self.fake.listen={4100:{"127.0.0.1"}}; self.fake.active.add(s["unit"]); self.fake.maps[4100]=s["target"]
        out=dev.catalog(self.store,self.fake); self.assertEqual(set(out["sessions"][0]), {"name","url","port","started_at","runtime"})
    def test_runtime_hint_mapping(self):
        self.assertEqual(dev.runtime_hint(["/usr/bin/node", "server.js"]), "node")
        self.assertEqual(dev.runtime_hint(["/usr/bin/npm", "run", "dev"]), "npm")
        self.assertEqual(dev.runtime_hint(["/home/x/.cache/node/pnpm", "dev"]), "pnpm")
        self.assertEqual(dev.runtime_hint(["yarnpkg", "dev"]), "yarn")
        self.assertEqual(dev.runtime_hint(["npx", "vite"]), "vite")
        self.assertEqual(dev.runtime_hint(["python3", "-m", "http.server"]), "python")
        self.assertEqual(dev.runtime_hint(["/usr/local/bin/uvicorn", "app:api"]), "python")
        self.assertIsNone(dev.runtime_hint(["/opt/bin/whatever", "serve"]))
        self.assertIsNone(dev.runtime_hint([]))
        self.assertIsNone(dev.runtime_hint(None))
    def test_catalog_includes_runtime_from_argv(self):
        s=self.session(); s["argv"]=[shutil.which("ls") or "/bin/ls", "x"]; self.store.write(s)
        self.fake.listen={4100:{"127.0.0.1"}}; self.fake.active.add(s["unit"]); self.fake.maps[4100]=s["target"]
        out=dev.catalog(self.store,self.fake)
        self.assertIsNone(out["sessions"][0]["runtime"])
        s["argv"]=["/usr/bin/pnpm", "run", "dev"]; self.store.write(s)
        out=dev.catalog(self.store,self.fake)
        self.assertEqual(out["sessions"][0]["runtime"], "pnpm")
    def test_catalog_sniffs_runtime_for_adopted_sessions(self):
        s=self.session(mode="adopted"); self.store.write(s)
        self.fake.listen={4100:{"127.0.0.1"}}; self.fake.active.add(s["unit"]); self.fake.maps[4100]=s["target"]
        out=dev.catalog(self.store,self.fake)
        self.assertIsNone(out["sessions"][0]["runtime"])
        self.fake.cmdline=["/usr/local/bin/node", "/opt/serve.js"]
        out=dev.catalog(self.store,self.fake)
        self.assertEqual(out["sessions"][0]["runtime"], "node")
    def test_gc_only_removes_exact_owned_mapping(self):
        self.store.write(self.session()); self.fake.maps[4100]="http://elsewhere"
        dev.reconcile(self.store,self.fake,True)
        self.assertIn(4100,self.fake.maps); self.assertFalse(any(c[:2]==["tailscale","serve"] for c in self.fake.calls))
    def test_adopted_gc_never_stops_backend(self):
        self.store.write(self.session(mode="adopted")); dev.reconcile(self.store,self.fake,True)
        self.assertFalse(any("systemctl" in c for c in self.fake.calls))
        self.assertIsNone(self.store.read("app"))
    def test_gc_preserves_live_startup_without_listener(self):
        s = self.session(state="starting"); self.store.write(s); self.fake.active.add(s["unit"])
        dev.reconcile(self.store, self.fake, True)
        self.assertEqual(self.store.read("app")["state"], "starting")
    def test_gc_preserves_recent_reserved_session(self):
        s = self.session(state="reserved"); self.store.write(s)
        dev.reconcile(self.store, self.fake, True)
        self.assertEqual(self.store.read("app")["state"], "reserved")
    def test_gc_removes_stale_pending_auto_without_touching_serve(self):
        s = dev.reserve(self.store, self.fake, "auto-app", "owned", source="auto", ttl=3600,
                        cwd="/tmp/app", project_id="/tmp/app", argv=[], environment={})
        s["created_at"] = "2000-01-01T00:00:00Z"; self.store.write(s)
        dev.reconcile(self.store, self.fake, True)
        self.assertIsNone(self.store.read("auto-app"))
        self.assertFalse(any(c[:2] == ["tailscale", "serve"] for c in self.fake.calls))
    def test_ready_adopted_requires_active_monitor(self):
        s = self.session(mode="adopted"); self.fake.listen={4100:{"127.0.0.1"}}; self.fake.maps[4100]=s["target"]
        self.assertFalse(dev.ready_record(s, self.fake))
        self.fake.active.add(s["unit"]); self.assertTrue(dev.ready_record(s, self.fake))
    def test_exact_loopback_rejects_changed_adopted_binding(self):
        self.fake.listen = {4100:{"127.0.0.1", "0.0.0.0"}}
        self.assertFalse(dev.exact_loopback_listener(self.fake, 4100))
    def test_exact_loopback_allows_tailscale_serve_listeners(self):
        self.fake.listen = {4100:{"127.0.0.1", "100.64.0.1", "fd7a:115c:a1e0::1234:5678"}}
        self.assertTrue(dev.exact_loopback_listener(self.fake, 4100))
    def test_listener_parser_and_foreground_serve_parser(self):
        class ParseSystem(dev.System):
            def command(me, argv, **kw):
                class R: returncode=0
                r=R(); r.stdout = "tcp LISTEN 0 128 127.0.0.1:4100 0.0.0.0:*\n" if argv[0] == "ss" else json.dumps({"Foreground":{"x":{"TCP":{"4100":{}},"Web":{f"{dev.HOSTNAME}:4100":{"Handlers":{"/":{"Proxy":"http://127.0.0.1:4100"}}}}}}})
                return r
        system=ParseSystem(); self.assertEqual(system.listeners(), {4100:{"127.0.0.1"}}); self.assertEqual(system.mapping(4100), dev.target_for(4100))
    def test_exact_loopback_normalizes_scoped_serve_addresses(self):
        system = dev.System()
        system.tailscale_addresses = self.fake.tailscale_addresses
        endpoints = [
            "127.0.0.1:4100",
            "100.64.0.1%tailscale0:4100",
            "[fd7a:115c:a1e0::1234:5678]%tailscale0:4100",
        ]
        def listen(addresses):
            output = "\n".join(f"LISTEN 0 128 {address} *:*" for address in addresses)
            system.command = lambda *args: SimpleNamespace(stdout=output)
            return dev.exact_loopback_listener(system, 4100)
        self.assertTrue(listen(endpoints))
        self.assertFalse(listen(endpoints[1:]))
        for unsafe in ("0.0.0.0:4100", "[::]:4100", "192.168.1.1%eth0:4100"):
            with self.subTest(unsafe=unsafe):
                self.assertFalse(listen(endpoints + [unsafe]))
    def test_owned_listener_parser_handles_optional_netid(self):
        class OwnedSystem(dev.System):
            def command(me, argv, **kw):
                class R: returncode=0
                r=R(); r.stdout = f'tcp LISTEN 0 128 127.0.0.1%lo:3000 0.0.0.0:* users:(("node",pid={os.getpid()},fd=20))\n'
                return r
        self.assertEqual(OwnedSystem().owned_listeners(os.getpid()), {3000:{"127.0.0.1"}})
    def test_tailscale_address_cache_keeps_last_good_value(self):
        class AddressSystem(dev.System):
            def __init__(me): super().__init__(); me.fail = False
            def command(me, argv, **kw):
                class R: pass
                r=R(); r.returncode = 1 if me.fail else 0; r.stdout = "" if me.fail else "100.64.0.1\nfd7a:115c:a1e0::1234:5678\n"
                return r
        system=AddressSystem()
        expected={"100.64.0.1", "fd7a:115c:a1e0::1234:5678"}
        self.assertEqual(system.tailscale_addresses(), expected)
        system.fail=True; system._tailscale_addresses_until=0
        self.assertEqual(system.tailscale_addresses(), expected)
    def test_stop_runs_systemctl_outside_lock(self):
        class MarkedStore(dev.Store):
            held = False
            @contextmanager
            def lock(me):
                with super().lock():
                    me.held = True
                    try: yield
                    finally: me.held = False
        store = MarkedStore(Path(self.tmp.name)/"marked", Path(self.tmp.name)/"public2"/"catalog.json")
        store.write(self.session()); fake = self.fake; fake.maps[4100] = dev.target_for(4100)
        def command(argv, **kw):
            if argv[:3] == ["systemctl", "--user", "stop"]: self.assertFalse(store.held)
            if argv[:2] == ["tailscale", "serve"]: fake.maps.pop(4100, None)
            fake.calls.append(argv)
            class R: returncode=0; stdout=""
            return R()
        fake.command = command
        dev.cmd_stop("app", store, fake); self.assertIsNone(store.read("app"))
    def test_start_foreground_serve_holds_lock_until_mapping(self):
        class MarkedStore(dev.Store):
            held=False
            @contextmanager
            def lock(me):
                with super().lock():
                    me.held=True
                    try: yield
                    finally: me.held=False
        store=MarkedStore(Path(self.tmp.name)/"serve", Path(self.tmp.name)/"public3"/"c.json"); s=self.session()
        class Process:
            pid=1
            def poll(me): return None
        def popen(argv):
            self.assertTrue(store.held); self.fake.maps[4100]=s["target"]; return Process()
        self.assertIsInstance(dev.start_foreground_serve(store,self.fake,s,popen=popen,sleep=lambda _:None), Process)
    def test_abort_startup_stops_unit_and_removes_state(self):
        s=self.session(state="publishing"); self.store.write(s); self.fake.active.add(s["unit"])
        def command(argv, **kw):
            self.fake.calls.append(argv)
            if argv[:3] == ["systemctl", "--user", "stop"]: self.fake.active.discard(s["unit"])
            class R: returncode=0; stdout=""
            return R()
        self.fake.command=command
        dev.abort_startup(self.store, self.fake, "app")
        self.assertIsNone(self.store.read("app"))
        self.assertTrue(any(c[:3] == ["systemctl", "--user", "stop"] for c in self.fake.calls))
    def test_stop_cleans_stale_absent_unit(self):
        self.store.write(self.session(state="failed"))
        def command(argv, **kw):
            self.fake.calls.append(argv)
            class R: returncode=5; stdout=""
            return R()
        self.fake.command=command
        dev.cmd_stop("app", self.store, self.fake)
        self.assertIsNone(self.store.read("app"))
    def test_failed_cleanup_off_conflict_preserves_state(self):
        s=self.session(state="failed"); self.store.write(s); self.fake.maps[4100]=s["target"]
        with self.assertRaises(dev.DevError): dev.abort_startup(self.store, self.fake, "app")
        self.assertEqual(self.store.read("app")["last_error"], "cleanup conflict: owned Serve mapping remains")

if __name__ == "__main__": unittest.main()
